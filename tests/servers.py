"""Real HTTP servers for the adapter tests, each on an ephemeral local port."""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from typing import Any
from wsgiref import simple_server


class Server:
    url: str

    def close(self) -> None:
        raise NotImplementedError


class Uvicorn(Server):
    def __init__(self, app: Any) -> None:
        import uvicorn

        config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=0,
            log_level="critical",
            lifespan="off",
            timeout_graceful_shutdown=2,
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 10
        while not self._server.started:
            if time.monotonic() > deadline:
                raise RuntimeError("uvicorn did not start")
            time.sleep(0.005)
        port = self._server.servers[0].sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"

    def close(self) -> None:
        self._server.should_exit = True
        self._thread.join(10)


class Hypercorn(Server):
    def __init__(self, app: Any) -> None:
        import asyncio
        import socket

        from hypercorn.asyncio import serve
        from hypercorn.config import Config

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        config = Config()
        config.bind = [f"127.0.0.1:{port}"]
        config.accesslog = config.errorlog = None
        config.graceful_timeout = 2
        self._stop: Any = None
        self._loop: Any = None
        started = threading.Event()

        async def main() -> None:
            self._loop = asyncio.get_running_loop()
            self._stop = asyncio.Event()
            started.set()
            await serve(app, config, shutdown_trigger=self._stop.wait)

        self._thread = threading.Thread(target=lambda: asyncio.run(main()), daemon=True)
        self._thread.start()
        started.wait(10)
        self.url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                return
            except OSError:
                time.sleep(0.01)
        raise RuntimeError("hypercorn did not start")

    def close(self) -> None:
        self._loop.call_soon_threadsafe(self._stop.set)
        self._thread.join(10)


class Werkzeug(Server):
    def __init__(self, app: Any) -> None:
        from werkzeug.serving import make_server

        logging.getLogger("werkzeug").setLevel(logging.CRITICAL)
        self._server = make_server("127.0.0.1", 0, app, threaded=True)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self.url = f"http://127.0.0.1:{self._server.server_port}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(10)


class Waitress(Server):
    def __init__(self, app: Any) -> None:
        from waitress.server import create_server

        logging.getLogger("waitress").setLevel(logging.CRITICAL)
        self._server = create_server(app, host="127.0.0.1", port=0, threads=4)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self.url = f"http://127.0.0.1:{self._server.effective_port}"

    def _run(self) -> None:
        # Closing the listening socket from another thread ends the loop.
        with contextlib.suppress(OSError):
            self._server.run()

    def close(self) -> None:
        self._server.close()
        self._thread.join(10)


class _QuietHandler(simple_server.WSGIRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass


class _QuietServer(simple_server.WSGIServer):
    def handle_error(self, request: Any, client_address: Any) -> None:
        pass


class Wsgiref(Server):
    """The standard library's server. It provides no raw request target."""

    def __init__(self, app: Any) -> None:
        self._server = simple_server.make_server(
            "127.0.0.1", 0, app, server_class=_QuietServer, handler_class=_QuietHandler
        )
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self.url = f"http://127.0.0.1:{self._server.server_port}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(10)
