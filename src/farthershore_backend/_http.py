"""The HTTP client the SDK uses to call the Farther Shore API.

Request verification makes no network call once configuration and keys are
cached, so this client is used rarely: to load them, and to deliver usage
reported after a response has started.
"""

from __future__ import annotations

import http.client
import os
import socket
import ssl
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from ._fork import renew_after_fork

MAX_RESPONSE_BYTES = 1 << 20


@dataclass(frozen=True)
class HTTPRequest:
    """A call the SDK makes to the Farther Shore API."""

    method: str
    url: str
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    body: bytes | None = field(default=None, repr=False)
    timeout: float = 10.0
    """The seconds for connecting, sending and reading the body, together.

    The default client does not count name lookup, and a host with several
    addresses gets this long to connect to each. No request waits for that: it
    stops waiting for a load by itself.
    """


@dataclass(frozen=True)
class HTTPResponse:
    """The answer to an :class:`HTTPRequest`. Header names are lower case."""

    status: int
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes = b""


HTTPClient = Callable[[HTTPRequest], HTTPResponse]
"""The function the SDK makes HTTP calls with: ``Client(http_client=...)``."""

_HTTPS = "https"
_HTTP = "http"
_DEFAULT_PORTS = {_HTTPS: 443, _HTTP: 80}

_CLOSED_BY_SERVER = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    BrokenPipeError,
    ConnectionResetError,
)


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("timed out")
    return left


def _read(response: http.client.HTTPResponse, sock: socket.socket, deadline: float) -> bytes:
    """Read a body, and stop once it passes the size limit or the deadline.

    A socket's timeout covers one read, so a server that sends a byte now and
    then would never reach it.
    """
    body = bytearray()
    while not response.isclosed() and len(body) <= MAX_RESPONSE_BYTES:
        sock.settimeout(_remaining(deadline))
        chunk = response.read1(MAX_RESPONSE_BYTES + 1 - len(body))
        if not chunk:
            # Older Pythons leave a response open once its last byte is read,
            # and its connection then refuses the next request.
            response.close()
            break
        body += chunk
    return bytes(body)


class PooledTransport:
    """The default HTTP client: the standard library's, with keep-alive."""

    def __init__(self, *, max_idle_per_host: int = 4) -> None:
        self._max_idle = max_idle_per_host
        self._lock = threading.Lock()
        self._idle: dict[tuple[str, str, int], list[http.client.HTTPConnection]] = {}
        self._tls: ssl.SSLContext | None = None
        self._pid = os.getpid()
        renew_after_fork(self)

    def renew(self) -> None:
        """Replace the lock in a forked process."""
        self._lock = threading.Lock()

    def __call__(self, request: HTTPRequest) -> HTTPResponse:
        parts = urlsplit(request.url)
        if parts.scheme not in _DEFAULT_PORTS or not parts.hostname:
            raise ValueError(f"unsupported URL: {request.url!r}")
        port = parts.port or _DEFAULT_PORTS[parts.scheme]
        key = (parts.scheme, parts.hostname, port)
        target = parts.path or "/"
        if parts.query:
            target += f"?{parts.query}"
        deadline = time.monotonic() + request.timeout
        retried = False
        while True:
            connection, reused = self._acquire(key, _remaining(deadline), fresh=retried)
            try:
                connection.request(
                    request.method, target, body=request.body, headers=dict(request.headers)
                )
                # Kept because the connection lets go of it with the last response.
                sock = connection.sock
                sock.settimeout(_remaining(deadline))
                response = connection.getresponse()
                body = _read(response, sock, deadline)
            except _CLOSED_BY_SERVER:
                connection.close()
                # An idle connection may have been closed by the server: a
                # fresh one gets one try. Any other failure, a timeout
                # included, is the caller's to handle.
                if reused and not retried:
                    retried = True
                    continue
                raise
            except (http.client.HTTPException, OSError):
                connection.close()
                raise
            if len(body) > MAX_RESPONSE_BYTES:
                connection.close()
                raise OSError(f"response body exceeded {MAX_RESPONSE_BYTES} bytes")
            headers = {name.lower(): value for name, value in response.getheaders()}
            if response.will_close:
                connection.close()
            else:
                self._release(key, connection)
            return HTTPResponse(status=response.status, headers=headers, body=body)

    def close(self) -> None:
        with self._lock:
            idle, self._idle = self._idle, {}
        for connections in idle.values():
            for connection in connections:
                connection.close()

    def _acquire(
        self, key: tuple[str, str, int], timeout: float, *, fresh: bool = False
    ) -> tuple[http.client.HTTPConnection, bool]:
        with self._lock:
            if self._pid != os.getpid():
                # A forked worker must not write on its parent's connections.
                self._pid, self._idle = os.getpid(), {}
            connections = self._idle.get(key)
            connection = None
            if connections and not fresh:
                connection = connections.pop()
        if connection is not None:
            connection.timeout = timeout
            if connection.sock is not None:
                connection.sock.settimeout(timeout)
            return connection, True
        scheme, host, port = key
        if scheme == _HTTPS:
            if self._tls is None:
                self._tls = ssl.create_default_context()
            return http.client.HTTPSConnection(
                host, port, timeout=timeout, context=self._tls
            ), False
        return http.client.HTTPConnection(host, port, timeout=timeout), False

    def _release(self, key: tuple[str, str, int], connection: http.client.HTTPConnection) -> None:
        with self._lock:
            connections = self._idle.setdefault(key, [])
            if len(connections) < self._max_idle:
                connections.append(connection)
                return
        connection.close()
