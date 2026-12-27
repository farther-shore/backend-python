"""The WSGI adapter under gunicorn: several worker processes, each with threads."""

from __future__ import annotations

import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from farthershore_backend import ErrorCode
from farthershore_backend.testing import FakePlatform, member

CALLER = member("org-1", "user-1")
WORKERS = 2


class Server:
    def __init__(self, port: int, reports: Path, platform: FakePlatform) -> None:
        self.port, self._reports, self.platform = port, reports, platform

    def request(self, method: str, target: str, body: bytes = b"", headers: dict | None = None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        signed = headers or self.platform.sign(method, target, body=body, caller=CALLER)
        connection.request(method, target, body=body or None, headers=signed)
        return connection, connection.getresponse()

    def reports(self) -> list[dict]:
        if not self._reports.exists():
            return []
        return [json.loads(line) for line in self._reports.read_text().splitlines()]

    def wait_for_reports(self, count: int) -> list[dict]:
        deadline = time.monotonic() + 10
        while len(self.reports()) < count and time.monotonic() < deadline:
            time.sleep(0.02)
        return self.reports()


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    seed = os.urandom(32)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    reports = tmp_path / "reports.jsonl"
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "gunicorn",
            "--worker-class=gthread",
            f"--workers={WORKERS}",
            "--threads=4",
            f"--bind=127.0.0.1:{port}",
            "--graceful-timeout=10",
            "--log-level=error",
            "gunicorn_app:app",
        ],
        cwd=Path(__file__).parent,
        env={**os.environ, "FS_TEST_SEED": seed.hex(), "FS_TEST_REPORTS": str(reports)},
    )
    try:
        deadline = time.monotonic() + 20
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                assert process.poll() is None and time.monotonic() < deadline, (
                    "gunicorn did not start"
                )
                time.sleep(0.05)
        yield Server(port, reports, FakePlatform(signing_seed=seed))
        process.send_signal(signal.SIGTERM)
        assert process.wait(15) == 0
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def test_requests_verify_and_usage_rides_the_response(server: Server) -> None:
    target = "/v1/echo?path=a%2Fb&q=a+b"
    connection, response = server.request("POST", target, b'{"q":1}')
    body = json.loads(response.read())
    connection.close()
    assert response.status == 200
    assert body == {
        "body": {"q": 1},
        "org": "org-1",
        "platformHeaders": [],
        "query": "path=a%2Fb&q=a+b",
    }
    assert server.platform.header_usage(dict(response.getheaders())) == {"calls": {"calls": 1}}
    connection, unsigned = server.request("POST", "/v1/echo", b"{}", headers={"X": "1"})
    assert (unsigned.status, json.loads(unsigned.read())) == (
        401,
        {"error": ErrorCode.MISSING_SIGNATURE},
    )
    connection.close()


def test_the_path_is_verified_exactly_as_sent(server: Server) -> None:
    connection, response = server.request("GET", "/v1/files/a%2Fb%2fc")
    assert response.status == 404
    response.read()
    connection.close()


def test_a_stream_is_billed_when_it_completes_and_when_the_caller_leaves(server: Server) -> None:
    connection, response = server.request("GET", "/v1/stream")
    assert response.read() == b"abc"
    connection.close()
    assert [r["meters"] for r in server.wait_for_reports(1)] == [{"tokens": 6}]

    connection, response = server.request("GET", "/v1/stream-forever")
    raw = connection.sock
    assert response.read(1) == b"x"
    raw.shutdown(socket.SHUT_RDWR)
    response.close()
    connection.close()
    assert [r["meters"] for r in server.wait_for_reports(2)] == [{"tokens": 6}, {"tokens": 5}]


def test_a_chunked_webhook_over_the_limit_is_answered(server: Server) -> None:
    """Closing with much of the body unread would reset the connection instead."""
    for path in ("/_fs/webhooks", "/django/_fs/webhooks"):
        connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
        connection.request("POST", path, body=iter([b"x" * 65536] * 40), encode_chunked=True)
        response = connection.getresponse()
        assert (path, response.status) == (path, 413)
        assert json.loads(response.read()) == {"error": ErrorCode.PAYLOAD_TOO_LARGE}
        connection.close()


def test_the_in_memory_replay_store_covers_one_worker_process(server: Server) -> None:
    """Each worker remembers the ids it saw, so a replay gets through once per worker."""
    headers = server.platform.sign("POST", "/v1/echo", body=b"{}", caller=CALLER)
    statuses = []
    for _ in range(40):
        connection, response = server.request("POST", "/v1/echo", b"{}", headers=headers)
        statuses.append(response.status)
        response.read()
        connection.close()
    assert set(statuses) == {200, 401}
    assert 1 <= statuses.count(200) <= WORKERS


def test_usage_still_being_delivered_survives_a_graceful_stop(server: Server) -> None:
    for _ in range(8):
        connection, response = server.request("GET", "/v1/stream")
        response.read()
        connection.close()
    assert len(server.wait_for_reports(8)) == 8
