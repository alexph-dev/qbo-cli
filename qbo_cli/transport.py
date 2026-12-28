"""HTTP session with connection reuse and retries that cannot duplicate a write."""

from __future__ import annotations

import socket
import time
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError

from qbo_cli.errors import err_print

CONNECT_TIMEOUT = 6
RETRY_DELAYS = (0.5, 1.0)


class _HTTPSConnection(HTTPSConnection):
    """HTTPS connection that reports a stalled TLS handshake as a connect timeout."""

    def connect(self) -> None:
        """Connect and complete the TLS handshake.

        Raises:
            ConnectTimeoutError: If the handshake stalls. urllib3 applies the connect
                timeout here but reports a read timeout, which is indistinguishable
                from one that occurs after the request was sent.
        """
        try:
            super().connect()
        except socket.timeout as error:
            raise ConnectTimeoutError(self, f"TLS handshake with {self.host} timed out") from error


class _HTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _HTTPSConnection


class _HTTPSAdapter(HTTPAdapter):
    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        """Create the pool manager with the handshake-aware HTTPS pool."""
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            **self.poolmanager.pool_classes_by_scheme,
            "https": _HTTPSConnectionPool,
        }


class RetrySession(requests.Session):
    """Keep-alive session that retries only when a repeat cannot duplicate a write."""

    def __init__(self) -> None:
        super().__init__()
        self.mount("https://", _HTTPSAdapter())

    def request(self, method: str, url: str, *args: Any, **kwargs: Any) -> requests.Response:  # type: ignore[override]
        """Send a request, retrying connection failures with a short backoff.

        A connect timeout precedes any request bytes, so every method retries it.
        Other connection errors may follow a processed request, so only GET does.

        Args:
            method: HTTP method.
            url: Request URL.
            *args: Positional arguments for ``requests.Session.request``.
            **kwargs: Keyword arguments for ``requests.Session.request``.

        Returns:
            The HTTP response.

        Raises:
            requests.RequestException: If the failure is not retryable or persists.
        """
        retryable = requests.ConnectionError if method == "GET" else requests.ConnectTimeout
        for delay in RETRY_DELAYS:
            try:
                return super().request(method, url, *args, **kwargs)
            except retryable as error:
                err_print(f"Connection failed ({type(error).__name__}), retrying in {delay}s...")
                self.close()
                time.sleep(delay)
        return super().request(method, url, *args, **kwargs)
