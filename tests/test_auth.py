"""Offline OAuth, token storage and profile regression tests."""

from __future__ import annotations

import json
import os
import time
from argparse import Namespace
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from stat import S_IMODE
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

import pytest
import requests

from qbo_cli import auth, config
from qbo_cli import auth_helpers as helpers
from qbo_cli.auth import TokenManager
from qbo_cli.config import Config
from qbo_cli.constants import AUTH_URL, SCOPE, TOKEN_URL

NOW = 1_700_000_000
RESPONSE = {"access_token": "new", "refresh_token": "next", "expires_in": 3600}
CALLBACK = "code=a%2Bb&realmId=42&state=expected"


@pytest.fixture
def post(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Replace OAuth HTTP calls with a successful response by default."""
    request = Mock()
    request.return_value.status_code = 200
    request.return_value.json.return_value = RESPONSE
    monkeypatch.setattr(requests.Session, "request", request)
    return request


@pytest.fixture
def manager(tmp_path: Path, fake_config: Config, monkeypatch: pytest.MonkeyPatch, post: Mock) -> TokenManager:
    """Isolate both the facade and Config paths from user files."""
    for module in (auth, config):
        monkeypatch.setattr(module, "QBO_DIR", tmp_path)
        monkeypatch.setattr(module, "CONFIG_PATH", tmp_path / "config.json")
    return TokenManager(fake_config)


@pytest.mark.parametrize("delta, fresh", [(301, True), (300, False), (100, False), (-1, False), (None, False)])
def test_freshness(delta: int | None, fresh: bool) -> None:
    """Check the exclusive refresh margin and absent expiry."""
    tokens = {} if delta is None else {"expires_at": NOW + delta}
    assert helpers._is_token_fresh(tokens, now=NOW) is fresh


def test_envelope_and_status(fake_config: Config) -> None:
    """Verify the complete storage and status schemas at fixed times."""
    tokens = helpers._build_token_envelope(RESPONSE, realm_id="42", created_at=1, now=NOW)
    assert tokens == {
        "access_token": "new",
        "refresh_token": "next",
        "token_type": "bearer",
        "realm_id": "42",
        "created_at": 1,
        "refreshed_at": NOW,
        "expires_at": NOW + 3600,
        "refresh_expires_at": NOW + 8640000,
    }
    assert helpers._build_token_status(fake_config, tokens, now=NOW) == {
        "profile": "prod",
        "sandbox": False,
        "realm_id": "42",
        "access_token_valid": True,
        "access_token_expires": time.ctime(NOW + 3600),
        "access_token_remaining_min": 60,
        "refresh_token_expires": time.ctime(NOW + 8640000),
        "refresh_token_remaining_days": 100,
        "last_refreshed": time.ctime(NOW),
    }
    expired = helpers._build_token_status(fake_config, tokens, now=NOW + 8640001)
    assert expired["access_token_valid"] is False
    assert expired["access_token_remaining_min"] == expired["refresh_token_remaining_days"] == 0
    assert helpers._refresh_days_remaining(tokens, now=NOW + 43200) == 99.5


def test_authorization_url(fake_config: Config) -> None:
    """Verify the authorization request including encoded state."""
    url = auth._build_auth_url(fake_config, "a+b")
    assert url.split("?")[0] == AUTH_URL
    assert parse_qs(urlparse(url).query) == {
        "client_id": [fake_config.client_id],
        "scope": [SCOPE],
        "redirect_uri": [fake_config.redirect_uri],
        "response_type": ["code"],
        "state": ["a+b"],
    }


def test_manual_callback() -> None:
    """Decode the same values from a query and pasted URL."""
    assert helpers._parse_callback_query(CALLBACK, "expected") == ("a+b", "42", None)
    with patch("builtins.input", return_value=f"http://localhost/?{CALLBACK}"):
        assert auth._read_manual_callback("url", "expected") == ("a+b", "42")


@pytest.mark.parametrize(
    "query, message",
    [
        ("code=a&realmId=42&state=wrong", "OAuth state mismatch"),
        ("", "Could not parse code and realmId"),
        ("realmId=42&state=expected", "Could not parse code and realmId"),
        ("code=a&state=expected", "Could not parse code and realmId"),
    ],
)
def test_bad_callback(query: str, message: str, capsys: pytest.CaptureFixture[str]) -> None:
    """Reject mismatched state and incomplete callbacks before exchange."""
    code, realm, error = helpers._parse_callback_query(query, "expected")
    assert code is realm is None
    assert error
    with patch("builtins.input", return_value=f"http://localhost/?{query}"), pytest.raises(SystemExit) as exc:
        auth._read_manual_callback("url", "expected")
    assert exc.value.code == 1
    assert message in capsys.readouterr().err


def test_callback_server(manager: TokenManager) -> None:
    """Exercise the handler without binding a socket and retry after a bad callback."""
    with patch.object(auth, "HTTPServer") as server:
        listener = server.return_value.__enter__.return_value
        queries = iter(["code=a&state=expected", "state=wrong", CALLBACK])
        handler = Mock()

        def handle_request() -> None:
            handler.path = f"/?{next(queries)}"
            server.call_args.args[1].do_GET(handler)

        listener.handle_request.side_effect = handle_request
        assert auth._run_callback_server("url", manager.config, 0, "expected") == ("a+b", "42")
        assert [call.args[0] for call in handler.send_response.call_args_list] == [400, 400, 200]
        assert handler.wfile.write.call_args_list[0].args == (b"Missing code or realmId parameter",)
        server.return_value.__exit__.assert_called_once()


@pytest.mark.parametrize("failure", [SystemExit, KeyboardInterrupt])
def test_callback_cleanup(fake_config: Config, failure: type[BaseException]) -> None:
    """Release the listening socket on timeout or interruption."""
    with patch.object(auth, "HTTPServer") as server, patch.object(auth, "time") as clock:
        clock.time.side_effect = [0, 301 if failure is SystemExit else 1]
        server.return_value.__enter__.return_value.handle_request.side_effect = KeyboardInterrupt
        with pytest.raises(failure):
            auth._run_callback_server("url", fake_config, 0, "expected")
        assert server.return_value.__exit__.call_args.args[0] is failure


def test_atomic_write(tmp_path: Path) -> None:
    """Create a private directory and write config bytes with one newline."""
    target = tmp_path / "private" / "config.json"
    helpers._atomic_write_json(target, RESPONSE, trailing_newline=True)
    assert target.read_bytes() == (json.dumps(RESPONSE, indent=2) + "\n").encode()
    assert S_IMODE(target.stat().st_mode) == 0o600
    assert S_IMODE(target.parent.stat().st_mode) == 0o700
    assert list(target.parent.iterdir()) == [target]


def test_save(manager: TokenManager) -> None:
    """Write token bytes without a newline and tighten an existing directory."""
    target = manager.config.tokens_path
    target.parent.chmod(0o755)
    manager.save(RESPONSE)
    assert manager._tokens == manager.load() == RESPONSE
    assert target.read_bytes() == json.dumps(RESPONSE, indent=2).encode()
    assert S_IMODE(target.stat().st_mode) == 0o600
    assert S_IMODE(target.parent.stat().st_mode) == 0o700
    assert list(target.parent.iterdir()) == [target]


@pytest.mark.parametrize("operation", ["write", "replace"])
def test_failed_save(manager: TokenManager, operation: str) -> None:
    """Keep old data and remove partially written secrets after failures."""
    target = manager.config.tokens_path
    manager.save(RESPONSE)
    fdopen = os.fdopen

    @contextmanager
    def failing_writer(fd: int, mode: str, encoding: str) -> Iterator[Mock]:
        with fdopen(fd, mode, encoding=encoding) as stream:
            assert S_IMODE(os.fstat(fd).st_mode) == 0o600
            stream.write("partial")
            yield Mock(write=Mock(side_effect=OSError("disk full")))

    failure = (
        patch.object(os, "fdopen", failing_writer)
        if operation == "write"
        else patch.object(os, "replace", side_effect=OSError("disk full"))
    )
    with failure, pytest.raises(OSError, match="disk full"):
        manager.save({"access_token": "other"})
    assert manager._tokens == manager.load() == RESPONSE
    assert list(target.parent.iterdir()) == [target]


def test_legacy_tokens(manager: TokenManager, capsys: pytest.CaptureFixture[str]) -> None:
    """Only prod may claim legacy credentials."""
    legacy = auth.QBO_DIR / "tokens.json"
    legacy.write_text(json.dumps(RESPONSE))
    legacy.chmod(0o644)
    manager.config.profile = "dev"
    with pytest.raises(SystemExit):
        manager.load()
    assert "No tokens found for profile 'dev'" in capsys.readouterr().err
    manager.config.profile = "prod"
    assert manager.load() == RESPONSE
    assert not legacy.exists()
    assert S_IMODE(manager.config.tokens_path.stat().st_mode) == 0o600


@pytest.mark.parametrize("raw", ["{", "[]", "null"])
def test_corrupt_files(manager: TokenManager, raw: str, capsys: pytest.CaptureFixture[str]) -> None:
    """Reject broken token envelopes and treat broken setup data as empty."""
    target = manager.config.tokens_path
    target.write_text(raw)
    auth.CONFIG_PATH.write_text(raw)
    with pytest.raises(SystemExit) as exc:
        manager.load()
    assert exc.value.code == 1
    assert capsys.readouterr().err == f"Error: Token file corrupted. Delete {target} and re-run: qbo auth init\n"
    assert auth._load_all_profiles() == {}
    assert helpers._parse_profiles_json(raw) == ({}, False)


def test_fresh_token(manager: TokenManager, post: Mock, capsys: pytest.CaptureFixture[str]) -> None:
    """Warn about a near-expiry refresh token without contacting Intuit."""
    now = time.time()
    manager.save({"access_token": "current", "expires_at": now + 3600, "refresh_expires_at": now + 13 * 86400})
    assert manager.get_valid_token() == "current"
    assert "Refresh token expires in 13.0 days" in capsys.readouterr().err
    post.assert_not_called()
    assert not manager.config.tokens_path.with_suffix(".lock").exists()


def test_locked_refresh(manager: TokenManager, post: Mock) -> None:
    """Refresh once, preserve metadata and reuse disk state for a racing caller."""
    stale = {"refresh_token": "old", "realm_id": "42", "created_at": 1}
    manager.save(stale)
    post.return_value.json.return_value = {**RESPONSE, "x_refresh_token_expires_in": 7200}
    with patch.object(os, "open", wraps=os.open) as opened:
        assert manager.get_valid_token() == "new"
    lock = manager.config.tokens_path.with_suffix(".lock")
    opened.assert_any_call(lock, os.O_CREAT | os.O_RDWR, 0o600)
    assert S_IMODE(lock.stat().st_mode) == 0o600
    stored = manager.load()
    assert stored["realm_id"] == "42"
    assert stored["created_at"] == 1
    assert stored["refresh_token"] == "next"
    assert stored["refresh_expires_at"] == stored["refreshed_at"] + 7200
    assert manager._locked_refresh(stale) == "new"
    post.assert_called_once_with(
        "POST",
        TOKEN_URL,
        data={"grant_type": "refresh_token", "refresh_token": "old"},
        auth=(manager.config.client_id, manager.config.client_secret),
        json=None,
        timeout=(6, 30),
    )


def test_exchange(manager: TokenManager, post: Mock) -> None:
    """Exchange the code with the configured redirect and persist the envelope."""
    tokens = manager.exchange_code("abc", "42")
    post.assert_called_once_with(
        "POST",
        TOKEN_URL,
        data={"grant_type": "authorization_code", "code": "abc", "redirect_uri": manager.config.redirect_uri},
        auth=(manager.config.client_id, manager.config.client_secret),
        json=None,
        timeout=(6, 30),
    )
    assert tokens == manager.load()
    assert tokens["realm_id"] == "42"
    assert tokens["access_token"] == "new"


@pytest.mark.parametrize(
    "response_data",
    [
        (400, {"error": "invalid_grant"}, "Re-authorize: qbo auth init"),
        (400, {"error": "bad", "error_description": "details"}, "Token refresh failed: bad — details"),
        (400, None, "Token refresh failed (400): offline"),
        (500, None, "Token refresh failed (HTTP 500): offline"),
    ],
)
def test_refresh_error(
    manager: TokenManager, post: Mock, capsys: pytest.CaptureFixture[str], response_data: tuple[int, dict | None, str]
) -> None:
    """Keep the previous refresh token after endpoint failures."""
    stale = {"refresh_token": "old"}
    manager.save(stale)
    status, body, message = response_data
    response = post.return_value
    response.ok = False
    response.status_code = status
    response.text = "offline"
    if body is None:
        response.json.side_effect = ValueError
    else:
        response.json.return_value = body
    with pytest.raises(SystemExit) as exc:
        manager.refresh_if_needed()
    assert exc.value.code == 1
    assert message in capsys.readouterr().err
    assert manager.load() == stale


@pytest.mark.parametrize(
    "failure, message",
    [
        (requests.ConnectionError, "Network error during code exchange. Check your connection."),
        (requests.Timeout, "Timeout during code exchange. Intuit OAuth may be down."),
        (None, "Code exchange failed (HTTP 500): offline"),
    ],
)
def test_exchange_error(
    manager: TokenManager, post: Mock, capsys: pytest.CaptureFixture[str], failure: type[Exception] | None, message: str
) -> None:
    """Report exchange errors without saving tokens."""
    post.side_effect = failure
    post.return_value.configure_mock(ok=False, status_code=500, text="offline")
    with pytest.raises(SystemExit) as exc:
        manager.exchange_code("abc", "42")
    assert exc.value.code == 1
    assert message in capsys.readouterr().err
    assert not manager.config.tokens_path.exists()


@pytest.mark.parametrize("label", ["Token refresh", "Code exchange"])
@pytest.mark.parametrize("missing", [None, "non-object", *RESPONSE])
def test_invalid_success(
    manager: TokenManager, post: Mock, capsys: pytest.CaptureFixture[str], label: str, missing: str | None
) -> None:
    """Handle invalid JSON and each missing required field for both grants."""
    if missing == "non-object":
        post.return_value.json.return_value = []
    elif missing is None:
        post.return_value.json.side_effect = ValueError
    else:
        post.return_value.json.return_value = {k: v for k, v in RESPONSE.items() if k != missing}
    with pytest.raises(SystemExit) as exc:
        if label == "Token refresh":
            manager._fetch_fresh_tokens({"refresh_token": "old"})
        else:
            manager.exchange_code("abc", "42")
    assert exc.value.code == 1
    assert capsys.readouterr().err == f"Error: {label} failed: invalid token response from Intuit.\n"
    assert not manager.config.tokens_path.exists()


def test_setup_migration(manager: TokenManager, capsys: pytest.CaptureFixture[str]) -> None:
    """Preserve legacy prod settings and add sandbox defaults for dev."""
    existing = {
        "client_id": "old",
        "realm_id": "42",
        "staff_cash_account_pattern": "cash",
        "staff_cash_chats": [1],
        "staff_cash_receipt_chats": [],
    }
    auth.CONFIG_PATH.write_text(json.dumps(existing))
    creds = ("client", "short", "uri")
    section = {"client_id": "client", "client_secret": "short", "redirect_uri": "uri"}
    assert auth._build_profile_section(existing, "prod", creds) == {**existing, **section}
    manager.config.profile = "dev"
    with patch("builtins.input", side_effect=creds):
        auth.cmd_auth_setup(Namespace(), manager.config, manager)
    expected = {"prod": existing, "dev": {**section, "sandbox": True}}
    assert auth.CONFIG_PATH.read_text() == json.dumps(expected, indent=2) + "\n"
    assert "Migrating from legacy flat config" in capsys.readouterr().err
    assert auth._load_all_profiles() == expected
    assert helpers._format_secret_hint("") == ""
    assert helpers._format_secret_hint("short") == "***"
    assert helpers._format_secret_hint("abcd123456789wxyz") == "abcd...wxyz"


def test_status_and_refresh(manager: TokenManager, post: Mock, capsys: pytest.CaptureFixture[str]) -> None:
    """Exercise both CLI commands against a stale profile."""
    args = Namespace(format="text", output="json")
    manager.save({"refresh_token": "old"})
    with patch.object(auth, "output") as output:
        auth.cmd_auth_status(args, manager.config, manager)
        output.assert_called_once_with(auth._build_token_status(manager.config, manager.load()), "json")
    auth.cmd_auth_refresh(args, manager.config, manager)
    post.assert_called_once()
    assert "Token refreshed successfully" in capsys.readouterr().err
    assert manager.load()["access_token"] == "new"
