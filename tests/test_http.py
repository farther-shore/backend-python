from __future__ import annotations

import socket
import threading

import pytest

from farthershore_backend import HTTPRequest
from farthershore_backend._http import PooledTransport

OK = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"


class Server:
    """Answers the first request on each connection, then acts as told."""

    def __init__(self, after: str) -> None:
        self.after = after
        self.connections = 0
        self.requests = 0
        self._socket = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self._socket.getsockname()[1]}/"
        self._held: list[socket.socket] = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                connection, _ = self._socket.accept()
            except OSError:
                return
            self.connections += 1
            self._held.append(connection)
            threading.Thread(target=self._handle, args=(connection,), daemon=True).start()

    def _handle(self, connection: socket.socket) -> None:
        first = self.connections == 1
        try:
            if not connection.recv(65536):
                return
            self.requests += 1
            connection.sendall(OK)
            if not first:
                return
            if self.after == "close":
                connection.close()
            elif connection.recv(65536):
                self.requests += 1
        except OSError:
            # The test closed the connection while this thread was reading.
            return

    def close(self) -> None:
        self._socket.close()
        for connection in self._held:
            connection.close()


def test_a_connection_the_server_closed_while_idle_gets_one_fresh_try() -> None:
    server = Server("close")
    transport = PooledTransport()
    try:
        assert transport(HTTPRequest("GET", server.url)).body == b"ok"
        assert transport(HTTPRequest("GET", server.url)).body == b"ok"
        assert server.connections == 2
    finally:
        transport.close()
        server.close()


def test_a_timeout_on_a_reused_connection_is_not_sent_again() -> None:
    server = Server("hang")
    transport = PooledTransport()
    try:
        assert transport(HTTPRequest("POST", server.url, body=b"1")).body == b"ok"
        with pytest.raises(TimeoutError):
            transport(HTTPRequest("POST", server.url, body=b"2", timeout=0.2))
        assert (server.connections, server.requests) == (1, 2)
    finally:
        transport.close()
        server.close()


def test_the_retry_never_reuses_another_idle_connection() -> None:
    server = Server("close")
    server._handle = lambda connection: (  # type: ignore[method-assign]
        connection.recv(65536),
        connection.sendall(OK),
        server.connections <= 2 and connection.shutdown(socket.SHUT_RDWR),
    )
    transport = PooledTransport()
    try:
        key = ("http", "127.0.0.1", int(server.url.rsplit(":", 1)[1].strip("/")))
        first, _ = transport._acquire(key, 5)
        second, _ = transport._acquire(key, 5)
        for connection in (first, second):
            connection.request("GET", "/")
            connection.getresponse().read()
            transport._release(key, connection)
        assert transport(HTTPRequest("GET", server.url)).body == b"ok"
    finally:
        transport.close()
        server.close()


def test_a_forked_worker_does_not_reuse_its_parents_connections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = Server("hang")
    transport = PooledTransport()
    try:
        assert transport(HTTPRequest("GET", server.url)).body == b"ok"
        inherited = [c for pool in transport._idle.values() for c in pool]
        monkeypatch.setattr("os.getpid", lambda: 424242)
        assert transport(HTTPRequest("GET", server.url)).body == b"ok"
        assert server.connections == 2
    finally:
        for connection in inherited:
            connection.close()
        transport.close()
        server.close()
