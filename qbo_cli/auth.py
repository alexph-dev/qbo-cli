"""QBO OAuth token management and auth CLI commands."""

from __future__ import annotations

import fcntl
import json
import os
import secrets
import sys
import time
from argparse import Namespace
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse

import requests

from qbo_cli import auth_helpers as helpers
from qbo_cli.auth_helpers import _build_auth_url as _build_auth_url
from qbo_cli.config import Config
from qbo_cli.constants import (
    CONFIG_PATH,
    DEFAULT_REDIRECT,
    QBO_DIR,
    REFRESH_EXPIRY_WARN_DAYS,
    TOKEN_URL,
)
from qbo_cli.errors import die, err_print
from qbo_cli.output import output
from qbo_cli.transport import CONNECT_TIMEOUT, RetrySession


class TokenManager:
    """Thread-safe, file-locked token storage with auto-refresh."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self._tokens: dict | None = None

    def load(self) -> dict:
        """Load tokens from disk."""
        tp = self.config.tokens_path
        if not tp.exists():
            # Auto-migrate legacy tokens.json for prod profile
            legacy = QBO_DIR / "tokens.json"
            if self.config.profile == "prod" and legacy.exists():
                legacy.rename(tp)
                tp.chmod(0o600)
                err_print(f"Migrated {legacy} -> {tp}")
            else:
                die(f"No tokens found for profile '{self.config.profile}'. Run: qbo auth init")
        try:
            tokens = json.loads(tp.read_text())
        except json.JSONDecodeError:
            tokens = None
        if not isinstance(tokens, dict):
            die(f"Token file corrupted. Delete {tp} and re-run: qbo auth init")
        self._tokens = tokens
        return tokens

    def save(self, tokens: dict) -> None:
        """Persist tokens privately and cache them only after successful replacement."""
        helpers._atomic_write_json(self.config.tokens_path, tokens, dir_path=QBO_DIR)
        self._tokens = tokens

    def get_valid_token(self) -> str:
        """Return a valid access token, refreshing if needed."""
        tokens = self.load()
        self._warn_refresh_expiry(tokens)
        if _is_token_fresh(tokens):
            return tokens["access_token"]
        return self._locked_refresh(tokens)

    def refresh_if_needed(self) -> str:
        """Run a locked refresh against the currently loaded tokens.

        Mirrors the historical CLI ``auth refresh`` behavior: skips the
        network call when the token is still inside the refresh margin.
        """
        return self._locked_refresh(self.load())

    def _warn_refresh_expiry(self, tokens: dict) -> None:
        """Warn to stderr if refresh token is nearing expiry."""
        days_left = helpers._refresh_days_remaining(tokens)
        if 0 < days_left < REFRESH_EXPIRY_WARN_DAYS:
            err_print(
                f"⚠ Refresh token expires in {days_left:.1f} days. "
                f"Run 'qbo auth init' to re-authorize before it expires."
            )

    def _locked_refresh(self, tokens: dict) -> str:
        """Refresh with exclusive file lock to prevent concurrent refresh."""
        lock_path = self.config.tokens_path.with_suffix(".lock")
        QBO_DIR.mkdir(parents=True, exist_ok=True)

        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, "r+") as lock_file:
            os.chmod(lock_path, 0o600)
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            try:
                # Re-read — another process may have refreshed
                current = self.load()
                if _is_token_fresh(current):
                    return current["access_token"]

                new_tokens = self._fetch_fresh_tokens(current)
                self.save(new_tokens)
                return new_tokens["access_token"]
            finally:
                fcntl.flock(lock_file, fcntl.LOCK_UN)

    def _fetch_fresh_tokens(self, tokens: dict) -> dict:
        """Call Intuit token endpoint to exchange a refresh token for a fresh envelope."""
        resp = self._post_token_endpoint(
            {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]},
            failure_label="Token refresh",
        )
        self._die_on_refresh_error(resp)
        return _decode_token_response(
            resp,
            "Token refresh",
            realm_id=tokens.get("realm_id", self.config.realm_id),
            created_at=tokens.get("created_at", time.time()),
        )

    def exchange_code(self, auth_code: str, realm_id: str) -> dict:
        """Exchange authorization code for tokens."""
        resp = self._post_token_endpoint(
            {
                "grant_type": "authorization_code",
                "code": auth_code,
                "redirect_uri": self.config.redirect_uri,
            },
            failure_label="Code exchange",
        )
        if not resp.ok:
            die(f"Code exchange failed (HTTP {resp.status_code}): {resp.text[:500]}")

        tokens = _decode_token_response(resp, "Code exchange", realm_id=realm_id, created_at=time.time())
        self.save(tokens)
        return tokens

    def _post_token_endpoint(self, payload: dict, *, failure_label: str) -> requests.Response:
        """POST to Intuit token endpoint with shared error handling."""
        try:
            with RetrySession() as session:
                return session.post(
                    TOKEN_URL,
                    data=payload,
                    auth=(self.config.client_id, self.config.client_secret),
                    timeout=(CONNECT_TIMEOUT, 30),
                )
        except requests.ConnectionError:
            die(f"Network error during {failure_label.lower()}. Check your connection.")
        except requests.Timeout:
            die(f"Timeout during {failure_label.lower()}. Intuit OAuth may be down.")

    @staticmethod
    def _die_on_refresh_error(resp: requests.Response) -> None:
        """Translate refresh-endpoint failures into actionable die() calls."""
        if resp.status_code == 400:
            try:
                body = resp.json()
            except ValueError:
                die(f"Token refresh failed (400): {resp.text[:500]}")
            if body.get("error") == "invalid_grant":
                die(
                    "Refresh token expired or revoked.\n"
                    "Re-authorize: qbo auth init\n"
                    "This happens if the token wasn't refreshed within 100 days."
                )
            die(f"Token refresh failed: {body.get('error', 'unknown')} — {body.get('error_description', '')}")

        if not resp.ok:
            die(f"Token refresh failed (HTTP {resp.status_code}): {resp.text[:500]}")


def _is_token_fresh(tokens: dict) -> bool:
    """Check freshness using the current time."""
    return helpers._is_token_fresh(tokens)


def _build_token_envelope(data: dict, *, realm_id: str, created_at: float) -> dict:
    """Build the stored token envelope using the current time."""
    return helpers._build_token_envelope(data, realm_id=realm_id, created_at=created_at)


def _decode_token_response(resp: requests.Response, failure_label: str, *, realm_id: str, created_at: float) -> dict:
    """Translate malformed OAuth success responses into CLI errors."""
    try:
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object")
        return _build_token_envelope(data, realm_id=realm_id, created_at=created_at)
    except (ValueError, KeyError):
        die(f"{failure_label} failed: invalid token response from Intuit.")


def cmd_auth_init(args: Namespace, config: Config, token_mgr: TokenManager) -> None:
    """Interactive OAuth authorization flow."""
    config.validate()
    oauth_state = secrets.token_hex(16)
    auth_url = _build_auth_url(config, oauth_state)

    if args.manual:
        code, realm_id = _read_manual_callback(auth_url, oauth_state)
    else:
        code, realm_id = _run_callback_server(auth_url, config, args.port, oauth_state)

    tokens = token_mgr.exchange_code(code, realm_id)
    err_print(f"✓ Authorized. Realm: {realm_id}")
    err_print(f"  Access token expires: {time.ctime(tokens['expires_at'])}")
    err_print(f"  Refresh token expires: {time.ctime(tokens['refresh_expires_at'])}")


def _read_manual_callback(auth_url: str, expected_state: str) -> tuple:
    """Print auth URL, read pasted redirect URL from stdin, validate and parse it."""
    print(f"Open this URL in a browser:\n\n{auth_url}\n", file=sys.stderr)
    print("After authorizing, paste the full redirect URL here:", file=sys.stderr)
    code, realm_id, error = helpers._parse_callback_query(urlparse(input().strip()).query, expected_state)
    if error == "state":
        die("OAuth state mismatch — possible CSRF. Try again.")
    if code is None or realm_id is None:
        die("Could not parse code and realmId from the redirect URL.")
    return code, realm_id


def _run_callback_server(auth_url: str, config: Config, port: int, expected_state: str) -> tuple:
    """Start temp HTTP server, print auth URL, wait for callback."""
    result: tuple[str, str] | None = None

    class Handler(BaseHTTPRequestHandler):
        """Capture the first valid OAuth redirect."""

        def do_GET(self) -> None:
            """Respond to a redirect and retain only validated credentials."""
            nonlocal result
            code, realm_id, error = helpers._parse_callback_query(urlparse(self.path).query, expected_state)
            if code is None or realm_id is None:
                self.send_response(400)
                self.end_headers()
                if error == "parameters":
                    self.wfile.write(b"Missing code or realmId parameter")
                else:
                    self.wfile.write(b"State mismatch - possible CSRF. Try again.")
                return
            result = code, realm_id
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"<h1>Authorization successful!</h1><p>You can close this tab.</p>")

        def log_message(self, *args: object) -> None:
            """Suppress request logs containing authorization codes."""

    with HTTPServer(("127.0.0.1", port), Handler) as server:
        err_print(f"Open this URL in a browser:\n\n{auth_url}\n")
        err_print(f"Waiting for callback on port {port}... (5 min timeout)")
        server.timeout = 30
        deadline = time.time() + 300
        while result is None:
            if time.time() > deadline:
                die("Timed out waiting for OAuth callback (5 min). Try again or use --manual mode.")
            server.handle_request()
    return result


def cmd_auth_status(args: Namespace, config: Config, token_mgr: TokenManager) -> None:
    """Show token status for active profile."""
    tokens = token_mgr.load()
    info = _build_token_status(config, tokens)
    output(info, getattr(args, "output", None) or args.format)


def _build_token_status(config: Config, tokens: dict) -> dict:
    """Build status using the current time."""
    return helpers._build_token_status(config, tokens)


def cmd_auth_refresh(args: Namespace, config: Config, token_mgr: TokenManager) -> None:
    """Refresh the active profile if needed."""
    config.validate()
    token_mgr.refresh_if_needed()
    err_print("✓ Token refreshed successfully")


def cmd_auth_setup(args: Namespace, config: Config, token_mgr: TokenManager) -> None:
    """Interactive config setup — creates/updates ~/.qbo/config.json with profiled format."""
    profile = config.profile
    _print_setup_header(profile)

    all_profiles = _load_all_profiles()
    existing = all_profiles.get(profile, {})

    creds = _collect_setup_credentials(existing)
    if not creds[0] or not creds[1]:
        die("Client ID and Client Secret are required.")

    all_profiles[profile] = _build_profile_section(existing, profile, creds)
    _write_profiles_atomic(all_profiles)
    _print_setup_next_steps(profile)


def _print_setup_header(profile: str) -> None:
    """Describe the setup prompts."""
    print(f"QuickBooks Online CLI — Setup (profile: {profile})")
    print("=" * 40)
    print()
    print("You need a QuickBooks app from https://developer.intuit.com")
    print("Go to: Dashboard → Create an app → Get your Client ID & Secret")
    print()


def _load_all_profiles() -> dict:
    """Load full config file (all profiles), migrating legacy flat shape under 'prod'."""
    if not CONFIG_PATH.exists():
        return {}
    profiles, migrated = helpers._parse_profiles_json(CONFIG_PATH.read_text())
    if migrated:
        err_print("Migrating from legacy flat config to profiled format.")
    return profiles


def _prompt_with_hint(label: str, current: str, *, secret: bool = False) -> str:
    """Prompt for ``label``, showing ``current`` as the default hint (masked when secret)."""
    display = helpers._format_secret_hint(current) if secret else current
    hint = f" [{display}]" if display else ""
    val = input(f"{label}{hint}: ").strip()
    return val if val else current


def _collect_setup_credentials(existing: dict) -> tuple:
    """Prompt for client_id, client_secret, redirect_uri and return as a tuple."""
    client_id = _prompt_with_hint("Client ID", existing.get("client_id", ""))
    client_secret = _prompt_with_hint("Client Secret", existing.get("client_secret", ""), secret=True)
    redirect_uri = _prompt_with_hint("Redirect URI", existing.get("redirect_uri", DEFAULT_REDIRECT))
    return client_id, client_secret, redirect_uri


def _build_profile_section(existing: dict, profile: str, creds: tuple) -> dict:
    """Build a profile while preserving existing booking settings."""
    return helpers._build_profile_section(existing, profile, creds)


def _write_profiles_atomic(all_profiles: dict) -> None:
    """Write the full config file atomically with restrictive permissions."""
    helpers._atomic_write_json(CONFIG_PATH, all_profiles, dir_path=QBO_DIR, trailing_newline=True)


def _print_setup_next_steps(profile: str) -> None:
    """Show profile-specific authorization commands."""
    profile_flag = f"--profile {profile} " if profile != "prod" else ""
    print()
    print(f"✓ Config saved to {CONFIG_PATH} (profile: {profile})")
    print()
    print("Next step — authorize with QuickBooks:")
    print(f"  qbo {profile_flag}auth init")
    print()
    print("On a headless server (no browser):")
    print(f"  qbo {profile_flag}auth init --manual")
