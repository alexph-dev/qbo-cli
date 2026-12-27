"""OAuth token, callback, profile and private JSON storage helpers."""

from __future__ import annotations

import json
import os
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from urllib.parse import parse_qs, urlencode

from qbo_cli.config import Config
from qbo_cli.constants import AUTH_URL, REFRESH_MARGIN_SEC, SCOPE


def _is_token_fresh(tokens: dict, *, now: float | None = None) -> bool:
    """Return whether the access token outlasts the refresh margin."""
    now = time.time() if now is None else now
    return now < tokens.get("expires_at", 0) - REFRESH_MARGIN_SEC


def _refresh_days_remaining(tokens: dict, *, now: float | None = None) -> float:
    """Return signed days until refresh token expiry."""
    now = time.time() if now is None else now
    return (tokens.get("refresh_expires_at", 0) - now) / 86400


def _build_token_envelope(data: dict, *, realm_id: str, created_at: float, now: float | None = None) -> dict:
    """Build the on-disk token envelope from an Intuit token response."""
    now = time.time() if now is None else now
    return {
        "access_token": data["access_token"],
        "refresh_token": data["refresh_token"],
        "expires_at": now + data["expires_in"],
        "refresh_expires_at": now + data.get("x_refresh_token_expires_in", 8640000),
        "realm_id": realm_id,
        "token_type": data.get("token_type", "bearer"),
        "created_at": created_at,
        "refreshed_at": now,
    }


def _build_token_status(config: Config, tokens: dict, *, now: float | None = None) -> dict:
    """Compose the human-readable token status payload for a profile."""
    now = time.time() if now is None else now
    access_exp = tokens.get("expires_at", 0)
    refresh_exp = tokens.get("refresh_expires_at", 0)
    return {
        "profile": config.profile,
        "sandbox": config.sandbox,
        "realm_id": tokens.get("realm_id"),
        "access_token_valid": access_exp > now,
        "access_token_expires": time.ctime(access_exp),
        "access_token_remaining_min": max(0, round((access_exp - now) / 60, 1)),
        "refresh_token_expires": time.ctime(refresh_exp),
        "refresh_token_remaining_days": max(0, round(_refresh_days_remaining(tokens, now=now), 1)),
        "last_refreshed": time.ctime(tokens.get("refreshed_at", 0)),
    }


def _build_auth_url(config: Config, oauth_state: str) -> str:
    """Construct the Intuit authorization URL with the given CSRF state."""
    params = urlencode(
        {
            "client_id": config.client_id,
            "scope": SCOPE,
            "redirect_uri": config.redirect_uri,
            "response_type": "code",
            "state": oauth_state,
        }
    )
    return f"{AUTH_URL}?{params}"


def _parse_callback_query(query: str, expected_state: str) -> tuple[str | None, str | None, str | None]:
    """Return decoded credentials or the failed checks in the redirect query."""
    params = parse_qs(query)
    # Manual entry reports missing fields first, while the server checks state first.
    missing = "code" not in params or "realmId" not in params
    if params.get("state", [None])[0] != expected_state:
        return None, None, "state_and_parameters" if missing else "state"
    if missing:
        return None, None, "parameters"
    return params["code"][0], params["realmId"][0], None


def _format_secret_hint(current: str) -> str:
    """Mask a stored secret for the setup prompt."""
    if not current:
        return ""
    return current[:4] + "..." + current[-4:] if len(current) > 12 else "***"


def _build_profile_section(existing: dict, profile: str, creds: tuple[str, str, str]) -> dict:
    """Assemble a profile section, preserving realm, sandbox and booking rules."""
    client_id, client_secret, redirect_uri = creds
    section: dict = {
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
    }
    if existing.get("realm_id"):
        section["realm_id"] = existing["realm_id"]
    if existing.get("sandbox"):
        section["sandbox"] = existing["sandbox"]
    elif profile == "dev":
        section["sandbox"] = True
    for key in ("staff_cash_account_pattern", "staff_cash_chats", "staff_cash_receipt_chats"):
        if key in existing:
            section[key] = existing[key]
    return section


def _parse_profiles_json(raw_text: str) -> tuple[dict, bool]:
    """Return setup profiles and whether a flat prod profile was migrated."""
    try:
        raw = json.loads(raw_text)
    except json.JSONDecodeError:
        return {}, False
    if not isinstance(raw, dict):
        return {}, False
    if "client_id" in raw:
        return {"prod": raw}, True
    return raw, False


def _atomic_write_json(
    target_path: Path, payload: dict, *, dir_path: Path | None = None, trailing_newline: bool = False
) -> None:
    """Replace a private JSON file, removing the temporary file if writing fails."""
    directory = dir_path or target_path.parent
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    fd, tmp_path = tempfile.mkstemp(prefix=f".{target_path.name}.", suffix=".tmp", dir=target_path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = -1
            fh.write(json.dumps(payload, indent=2) + ("\n" if trailing_newline else ""))
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target_path)
    except BaseException:
        if fd != -1:
            with suppress(OSError):
                os.close(fd)
        with suppress(OSError):
            os.unlink(tmp_path)
        raise
