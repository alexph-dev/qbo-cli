"""Connection reuse, timeout and retry tests against mocks and loopback sockets."""

from __future__ import annotations

import socket
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest.mock import Mock, call

import pytest
import requests

from qbo_cli import auth, client, transport
from qbo_cli.auth import TokenManager
from qbo_cli.client import QBOClient
from qbo_cli.config import Config

NETWORK_ERROR = "Network error connecting to QBO API. Check your connection."
TIMEOUT_ERROR = "QBO API request timed out (60s). Try again later."


@pytest.fixture(autouse=True)
def sleep(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Record backoff delays without waiting."""
    fake_sleep = Mock()
    monkeypatch.setattr(transport.time, "sleep", fake_sleep)
    return fake_sleep


@pytest.fixture
def send(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Replace the underlying requests call with a successful response by default."""
    request = Mock(return_value=Mock(ok=True, status_code=200))
    monkeypatch.setattr(requests.Session, "request", request)
    return request


@pytest.fixture
def qbo(fake_config: Config, fake_token_mgr: TokenManager) -> QBOClient:
    """Return a client with offline credentials."""
    return QBOClient(fake_config, fake_token_mgr)


def _refresh(config: Config) -> requests.Response:
    return TokenManager(config)._post_token_endpoint({}, failure_label="Token refresh")


@contextmanager
def _http_server(handle: Callable[[BaseHTTPRequestHandler], None]) -> Iterator[tuple[str, list[int], list[str]]]:
    """Serve loopback HTTP, yielding its URL, client ports and received methods."""
    ports: list[int] = []
    methods: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self) -> None:
            super().setup()
            ports.append(self.client_address[1])

        def do_GET(self) -> None:
            methods.append(self.command)
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            handle(self)

        do_POST = do_GET

        def log_message(self, *args: object) -> None:
            """Keep test output quiet."""

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", ports, methods
        finally:
            server.shutdown()


def _reply(handler: BaseHTTPRequestHandler) -> None:
    handler.send_response(200)
    handler.send_header("Content-Length", "2")
    handler.end_headers()
    handler.wfile.write(b"{}")


def _drop(handler: BaseHTTPRequestHandler) -> None:
    handler.close_connection = True


@contextmanager
def _stalled_tls_server() -> Iterator[tuple[str, socket.socket]]:
    """Accept TCP connections in the backlog but never answer the TLS handshake."""
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.setblocking(False)
        yield f"https://127.0.0.1:{listener.getsockname()[1]}", listener


def _count_connections(listener: socket.socket) -> int:
    count = 0
    while True:
        try:
            listener.accept()[0].close()
        except BlockingIOError:
            return count
        count += 1


def test_connection_reused(monkeypatch: pytest.MonkeyPatch, qbo: QBOClient) -> None:
    """Send consecutive reads and writes over one keep-alive connection."""
    with _http_server(_reply) as (url, ports, methods):
        monkeypatch.setattr(client, "PROD_BASE", url)
        for method in ("GET", "GET", "POST"):
            assert qbo.request(method, "invoice") == {}
        qbo._session.close()
    assert methods == ["GET", "GET", "POST"]
    assert len(ports) == 1


def test_split_timeouts(send: Mock, qbo: QBOClient, fake_config: Config) -> None:
    """Use a short connect timeout and keep the full read timeouts."""
    qbo.request("GET", "invoice/1")
    _refresh(fake_config)
    assert [sent.kwargs["timeout"] for sent in send.call_args_list] == [(6, 60), (6, 30)]


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_connect_timeout_recovers(send: Mock, sleep: Mock, qbo: QBOClient, method: str) -> None:
    """Retry a pre-send timeout for reads and writes, resending the same request."""
    send.side_effect = [requests.ConnectTimeout, requests.ConnectTimeout, send.return_value]
    assert qbo.request(method, "invoice", json_body={"Id": "1"}, raw_response=True) is send.return_value
    assert send.call_args_list == [send.call_args] * 3
    assert sleep.call_args_list == [call(0.5), call(1.0)]


def test_token_connect_timeout_recovers(send: Mock, sleep: Mock, fake_config: Config) -> None:
    """Retry a pre-send timeout at the token endpoint."""
    send.side_effect = [requests.ConnectTimeout, send.return_value]
    assert _refresh(fake_config) is send.return_value
    assert send.call_count == 2
    sleep.assert_called_once_with(0.5)


def test_get_connection_error_recovers(send: Mock, monkeypatch: pytest.MonkeyPatch, qbo: QBOClient) -> None:
    """Discard pooled sockets before repeating a read."""
    close = Mock()
    monkeypatch.setattr(qbo._session, "close", close)
    send.side_effect = [requests.ConnectionError, send.return_value]
    assert qbo.request("GET", "invoice/1", raw_response=True) is send.return_value
    assert send.call_count == 2
    close.assert_called_once_with()


@pytest.mark.parametrize(
    "method, failure, attempts, message",
    [
        ("GET", requests.ConnectTimeout, 3, NETWORK_ERROR),
        ("GET", requests.ConnectionError, 3, NETWORK_ERROR),
        ("GET", requests.ReadTimeout, 1, TIMEOUT_ERROR),
        ("POST", requests.ConnectTimeout, 3, NETWORK_ERROR),
        *(
            (method, failure, 1, message)
            for method in ("POST", "PUT", "DELETE")
            for failure, message in ((requests.ConnectionError, NETWORK_ERROR), (requests.ReadTimeout, TIMEOUT_ERROR))
        ),
    ],
)
def test_persistent_failure(
    send: Mock,
    qbo: QBOClient,
    capsys: pytest.CaptureFixture[str],
    method: str,
    failure: type[Exception],
    attempts: int,
    message: str,
) -> None:
    """Exit with the existing message, sending ambiguous writes only once."""
    send.side_effect = failure
    with pytest.raises(SystemExit) as exc:
        qbo.request(method, "invoice")
    assert exc.value.code == 1
    assert send.call_count == attempts
    assert capsys.readouterr().err.endswith(f"Error: {message}\n")


@pytest.mark.parametrize(
    "failure, attempts, message",
    [
        (requests.ConnectTimeout, 3, "Network error during token refresh. Check your connection."),
        (requests.ConnectionError, 1, "Network error during token refresh. Check your connection."),
        (requests.ReadTimeout, 1, "Timeout during token refresh. Intuit OAuth may be down."),
    ],
)
def test_token_persistent_failure(
    send: Mock,
    fake_config: Config,
    capsys: pytest.CaptureFixture[str],
    failure: type[Exception],
    attempts: int,
    message: str,
) -> None:
    """Never resend a token grant that Intuit may have consumed."""
    send.side_effect = failure
    with pytest.raises(SystemExit):
        _refresh(fake_config)
    assert send.call_count == attempts
    assert capsys.readouterr().err.endswith(f"Error: {message}\n")


@pytest.mark.parametrize("method, attempts", [("GET", 3), ("POST", 1)])
def test_dropped_after_send(monkeypatch: pytest.MonkeyPatch, qbo: QBOClient, method: str, attempts: int) -> None:
    """Deliver a write exactly once when the server closes without replying."""
    with _http_server(_drop) as (url, _, methods):
        monkeypatch.setattr(client, "PROD_BASE", url)
        with pytest.raises(SystemExit):
            qbo.request(method, "invoice", json_body={"Id": "1"})
    assert methods == [method] * attempts


@pytest.mark.parametrize("target", ["api", "token"])
def test_stalled_tls_handshake_retried(
    monkeypatch: pytest.MonkeyPatch, qbo: QBOClient, fake_config: Config, target: str
) -> None:
    """Treat a real handshake stall as a pre-send timeout, even for a POST."""
    monkeypatch.setattr(client, "CONNECT_TIMEOUT", 0.05)
    monkeypatch.setattr(auth, "CONNECT_TIMEOUT", 0.05)
    with _stalled_tls_server() as (url, listener):
        monkeypatch.setattr(client, "PROD_BASE", url)
        monkeypatch.setattr(auth, "TOKEN_URL", url)
        with pytest.raises(SystemExit):
            if target == "api":
                qbo.request("POST", "invoice")
            else:
                _refresh(fake_config)
        assert _count_connections(listener) == 3
