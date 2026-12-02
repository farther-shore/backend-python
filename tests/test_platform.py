from __future__ import annotations

import threading
import time
from typing import Any

import pytest

from conftest import Clock, Platform
from farthershore_backend import (
    Client,
    ErrorCode,
    FartherShoreError,
    HTTPResponse,
    IncomingRequest,
    MemoryNonceStore,
)
from farthershore_backend._nonce import RefreshLimiter
from farthershore_backend._platform import Flight, parse_config

BOOTSTRAP = "/v1/runtime/bootstrap"
JWKS = "/.well-known/jwks.json"


def refused(client: Client, request: IncomingRequest) -> FartherShoreError:
    with pytest.raises(FartherShoreError) as caught:
        client.verify_request(request)
    return caught.value


def error(status: int, code: str = "", message: str = "") -> HTTPResponse:
    if not code and not message:
        return HTTPResponse(status=status, body=b"")
    body = f'{{"error":{{"code":"{code}","message":"{message}"}}}}'.encode()
    return HTTPResponse(status=status, body=body)


def test_creating_a_client_makes_no_network_call(platform: Platform, client: Client) -> None:
    assert platform.calls == []


def test_ready_loads_configuration_and_reports_health(platform: Platform, client: Client) -> None:
    client.ready()
    assert platform.calls == [BOOTSTRAP, "/v1/runtime/health"]


def test_a_rejected_secret_key_is_an_invalid_token(platform: Platform, clock: Clock) -> None:
    client = platform.client(secret_key="fsrt_test_wrong", _now=clock)
    with pytest.raises(FartherShoreError) as caught:
        client.ready()
    assert (caught.value.code, caught.value.status) == (ErrorCode.INVALID_TOKEN, 401)
    assert "unknown secret key" in caught.value.message


def test_bootstrap_failure_on_a_cold_cache(
    platform: Platform, client: Client, clock: Clock
) -> None:
    platform.fail[BOOTSTRAP] = OSError("connection refused")
    assert refused(client, platform.request(clock=clock)).code == ErrorCode.JWKS_UNAVAILABLE
    clock.advance(6)
    platform.fail[BOOTSTRAP] = error(500, "internal", "boom")
    failure = refused(client, platform.request(clock=clock))
    # The status comes from the code, never from the platform's answer.
    assert (failure.code, failure.status) == (ErrorCode.JWKS_UNAVAILABLE, 401)
    assert "platform code: internal" in failure.message
    clock.advance(6)
    platform.fail[BOOTSTRAP] = error(503, ErrorCode.MISSING_TOKEN, "no key")
    assert refused(client, platform.request(clock=clock)).code == ErrorCode.MISSING_TOKEN
    clock.advance(6)
    platform.fail[BOOTSTRAP] = HTTPResponse(status=200, body=b"<html>")
    assert refused(client, platform.request(clock=clock)).code == ErrorCode.JWKS_UNAVAILABLE


def test_a_failing_platform_is_left_alone_for_a_few_seconds(
    platform: Platform, client: Client, clock: Clock
) -> None:
    """Traffic that arrives while the platform is down is not one call each."""
    platform.fail[BOOTSTRAP] = OSError("connection refused")
    for _ in range(10):
        assert refused(client, platform.request(clock=clock)).code == ErrorCode.JWKS_UNAVAILABLE
    assert platform.count(BOOTSTRAP) == 1
    clock.advance(6)
    refused(client, platform.request(clock=clock))
    assert platform.count(BOOTSTRAP) == 2
    del platform.fail[BOOTSTRAP]
    clock.advance(6)
    client.verify_request(platform.request(clock=clock))


def test_a_rejected_key_is_not_retried_at_once(platform: Platform, clock: Clock) -> None:
    client = platform.client(secret_key="fsrt_test_wrong", _now=clock)
    for _ in range(5):
        assert refused(client, platform.request(clock=clock)).code == ErrorCode.INVALID_TOKEN
    assert platform.count(BOOTSTRAP) == 1


def test_a_malformed_request_never_loads_the_configuration(
    platform: Platform, client: Client, clock: Clock
) -> None:
    junk = IncomingRequest(method="POST", path="/v1/echo", headers={"x-fs-signature": "x"})
    for _ in range(5):
        assert refused(client, junk).code == ErrorCode.MALFORMED_SIGNATURE
    huge = platform.request(clock=clock)
    huge = IncomingRequest(
        method=huge.method, path=huge.path, headers={**huge.headers, "x-fs-timestamp": "9" * 5000}
    )
    assert refused(client, huge).code == ErrorCode.MALFORMED_SIGNATURE
    assert platform.calls == []


def test_failing_keys_are_left_alone_for_a_few_seconds(
    platform: Platform, client: Client, clock: Clock
) -> None:
    platform.fail[JWKS] = OSError("connection refused")
    for _ in range(10):
        assert refused(client, platform.request(clock=clock)).code == ErrorCode.JWKS_UNAVAILABLE
    assert platform.count(JWKS) == 1
    clock.advance(6)
    refused(client, platform.request(clock=clock))
    assert platform.count(JWKS) == 2


def test_many_unknown_key_ids_cause_one_lookup(
    platform: Platform, client: Client, clock: Clock
) -> None:
    client.verify_request(platform.request(clock=clock))

    def with_key(kid: str) -> IncomingRequest:
        request = platform.request(clock=clock)
        return IncomingRequest(
            method=request.method,
            path=request.path,
            headers={**request.headers, "x-fs-key-id": kid},
        )

    for index in range(20):
        assert refused(client, with_key(f"junk-{index % 2}")).code == ErrorCode.UNKNOWN_KEY_ID
    assert platform.count(JWKS) == 2
    clock.advance(11)
    refused(client, with_key("junk-2"))
    assert platform.count(JWKS) == 3
    client.verify_request(platform.request(clock=clock))


def test_configuration_is_refreshed_after_its_lifetime(
    platform: Platform, client: Client, clock: Clock
) -> None:
    platform.overrides["refreshAfterSeconds"] = 60
    client.verify_request(platform.request(clock=clock))
    clock.advance(59)
    client.verify_request(platform.request(clock=clock))
    assert platform.count(BOOTSTRAP) == 1
    clock.advance(2)
    client.verify_request(platform.request(clock=clock))
    assert platform.count(BOOTSTRAP) == 2


def test_refresh_interval_has_a_floor(platform: Platform, client: Client, clock: Clock) -> None:
    platform.overrides["refreshAfterSeconds"] = 0
    client.verify_request(platform.request(clock=clock))
    clock.advance(29)
    client.verify_request(platform.request(clock=clock))
    assert platform.count(BOOTSTRAP) == 1


def test_stale_configuration_serves_for_five_minutes_then_refuses(
    platform: Platform, client: Client, clock: Clock
) -> None:
    platform.overrides["refreshAfterSeconds"] = 60
    client.verify_request(platform.request(clock=clock))
    platform.fail[BOOTSTRAP] = error(503)
    clock.advance(299)
    client.verify_request(platform.request(clock=clock))
    clock.advance(2)
    failure = refused(client, platform.request(clock=clock))
    assert failure.code == ErrorCode.JWKS_UNAVAILABLE
    assert "stale" in failure.message
    del platform.fail[BOOTSTRAP]
    clock.advance(6)
    client.verify_request(platform.request(clock=clock))


def test_a_key_rejected_on_refresh_refuses_at_once(
    platform: Platform, client: Client, clock: Clock
) -> None:
    platform.overrides["refreshAfterSeconds"] = 60
    client.verify_request(platform.request(clock=clock))
    platform.fail[BOOTSTRAP] = error(401, ErrorCode.INVALID_TOKEN, "revoked")
    clock.advance(61)
    assert refused(client, platform.request(clock=clock)).code == ErrorCode.INVALID_TOKEN


@pytest.mark.parametrize(
    "overrides",
    [
        {"backendIds": []},
        {"backendIds": ["be_other"]},
        {"backendIds": ["be_test", ""]},
        {"backendIds": ...},
        {"lock": ...},
        {"lock": {"surfaceHash": "", "lockVersion": 1}},
        {"lock": {"surfaceHash": "sha256:x", "lockVersion": -1}},
        {"lock": {"surfaceHash": "sha256:x", "lockVersion": None}},
        {"environments": ...},
        {"environments": [{"id": None, "slug": "", "name": "p", "kind": "production"}]},
        {"environments": [{"id": "e", "slug": "p", "name": "p", "kind": "production"}]},
        {"environments": [{"id": None, "slug": "p", "name": "p", "kind": "preview"}]},
        {"environments": [{"id": "", "slug": "p", "name": "p", "kind": "preview"}]},
        {"environments": [{"id": "e", "slug": "p", "name": "p", "kind": "staging"}]},
        {"environments": [{"id": "e", "slug": "p", "name": "p", "kind": ["preview"]}]},
        {
            "environments": [
                {"id": "e", "slug": "a", "name": "a", "kind": "preview"},
                {"id": "e", "slug": "b", "name": "b", "kind": "preview"},
            ]
        },
        {"environment": {"accepts": {"production": True, "nonProduction": "some"}}},
        {"verification": ...},
        {"business": ...},
    ],
    ids=str,
)
def test_a_malformed_configuration_is_refused(
    platform: Platform, client: Client, clock: Clock, overrides: dict[str, Any]
) -> None:
    platform.overrides.update(overrides)
    failure = refused(client, platform.request(clock=clock))
    assert failure.code == ErrorCode.JWKS_UNAVAILABLE


def test_parse_config_refuses_non_objects() -> None:
    for body in (None, [], "x", 3):
        with pytest.raises(FartherShoreError):
            parse_config(body)


def test_keys_are_cached_for_five_minutes(platform: Platform, client: Client, clock: Clock) -> None:
    client.verify_request(platform.request(clock=clock))
    clock.advance(299)
    client.verify_request(platform.request(clock=clock))
    assert platform.count(JWKS) == 1
    clock.advance(2)
    client.verify_request(platform.request(clock=clock))
    assert platform.count(JWKS) == 2


def test_stale_keys_serve_for_fifteen_minutes_then_refuse(
    platform: Platform, client: Client, clock: Clock
) -> None:
    client.verify_request(platform.request(clock=clock))
    platform.fail[JWKS] = error(503)
    clock.advance(899)
    client.verify_request(platform.request(clock=clock))
    clock.advance(2)
    failure = refused(client, platform.request(clock=clock))
    assert failure.code == ErrorCode.JWKS_UNAVAILABLE
    assert "900s limit" in failure.message
    del platform.fail[JWKS]
    clock.advance(6)
    client.verify_request(platform.request(clock=clock))


def test_an_unknown_key_id_is_looked_up_once_per_thirty_seconds(
    platform: Platform, client: Client, clock: Clock
) -> None:
    client.verify_request(platform.request(clock=clock))

    def unknown() -> IncomingRequest:
        request = platform.request(clock=clock)
        return IncomingRequest(
            method=request.method,
            path=request.path,
            headers={**request.headers, "x-fs-key-id": "rotated"},
        )

    assert refused(client, unknown()).code == ErrorCode.UNKNOWN_KEY_ID
    assert platform.count(JWKS) == 2
    for _ in range(5):
        assert refused(client, unknown()).code == ErrorCode.UNKNOWN_KEY_ID
    assert platform.count(JWKS) == 2
    clock.advance(31)
    refused(client, unknown())
    assert platform.count(JWKS) == 3


def test_malformed_keys_are_skipped(platform: Platform, client: Client, clock: Clock) -> None:
    platform.fail[JWKS] = HTTPResponse(
        status=200,
        body=b'{"keys":[{"kty":"RSA","kid":"fake-platform-key"},{"kid":7},"x"]}',
    )
    assert refused(client, platform.request(clock=clock)).code == ErrorCode.UNKNOWN_KEY_ID
    platform.fail[JWKS] = HTTPResponse(status=200, body=b'{"keys":"none"}')
    cold = platform.client(_now=clock)
    assert refused(cold, platform.request(clock=clock)).code == ErrorCode.JWKS_UNAVAILABLE


def test_concurrent_first_requests_share_one_configuration_fetch(platform: Platform) -> None:
    gate = threading.Event()
    inner = platform.transport

    def transport(request):
        gate.wait(5)
        time.sleep(0.01)
        return inner(request)

    client = platform.client(http_client=transport)
    errors: list[BaseException] = []

    def work() -> None:
        try:
            client.verify_request(platform.request())
        except BaseException as caught:
            errors.append(caught)

    threads = [threading.Thread(target=work) for _ in range(12)]
    for thread in threads:
        thread.start()
    time.sleep(0.05)
    gate.set()
    for thread in threads:
        thread.join()
    assert errors == []
    assert platform.count(BOOTSTRAP) == 1
    assert platform.count(JWKS) == 1


def test_flight_shares_errors_and_recovers() -> None:
    flight: Flight[int] = Flight()
    with pytest.raises(RuntimeError):
        flight.do(lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    assert flight.do(lambda: 7) == 7


def test_memory_nonce_store_remembers_for_its_window() -> None:
    clock = Clock()
    store = MemoryNonceStore(clock=clock)
    assert store.check_and_remember("a") is False
    assert store.check_and_remember("a") is True
    clock.advance(604)
    assert store.check_and_remember("a") is True
    clock.advance(2)
    assert store.check_and_remember("a") is False
    assert store.check_and_remember("a") is True
    assert len(store) == 1


def test_memory_nonce_store_expires_ids_in_order() -> None:
    clock = Clock()
    store = MemoryNonceStore(ttl_seconds=10, clock=clock)
    store.check_and_remember("a")
    clock.advance(6)
    store.check_and_remember("b")
    clock.advance(5)
    store.check_and_remember("c")
    assert len(store) == 2
    assert store.check_and_remember("b") is True
    assert store.check_and_remember("a") is False
    clock.advance(20)
    store.check_and_remember("d")
    assert len(store) == 1


def test_a_full_memory_nonce_store_refuses_new_ids() -> None:
    clock = Clock()
    store = MemoryNonceStore(max_entries=2, ttl_seconds=10, clock=clock)
    assert store.check_and_remember("a") is False
    assert store.check_and_remember("b") is False
    assert store.check_and_remember("c") is True
    assert store.check_and_remember("c") is True
    assert len(store) == 2
    clock.advance(11)
    assert store.check_and_remember("c") is False


def test_refresh_limiter_admits_one_refresh_per_key_per_window() -> None:
    clock = Clock()
    limiter = RefreshLimiter(window_seconds=30, max_keys=2, clock=clock)
    assert limiter.try_acquire("a") is True
    assert limiter.try_acquire("a") is False
    assert limiter.try_acquire("b") is True
    clock.advance(31)
    assert limiter.try_acquire("a") is True
    assert limiter.try_acquire("c") is True
    assert limiter.try_acquire("b") is True
    assert limiter.try_acquire("c") is False


def test_a_key_id_refused_without_a_lookup_is_looked_up_when_one_is_due(
    platform: Platform, client: Client, clock: Clock
) -> None:
    client.verify_request(platform.request(clock=clock))

    def with_key(kid: str) -> IncomingRequest:
        request = platform.request(clock=clock)
        return IncomingRequest(
            method=request.method,
            path=request.path,
            headers={**request.headers, "x-fs-key-id": kid},
        )

    assert refused(client, with_key("junk")).code == ErrorCode.UNKNOWN_KEY_ID
    assert platform.count(JWKS) == 2
    clock.advance(2)
    assert refused(client, with_key("rotated")).code == ErrorCode.UNKNOWN_KEY_ID
    assert platform.count(JWKS) == 2
    clock.advance(9)
    refused(client, with_key("rotated"))
    assert platform.count(JWKS) == 3


def test_a_key_id_is_not_remembered_as_missing_when_the_keys_could_not_be_read(
    platform: Platform, client: Client, clock: Clock
) -> None:
    client.verify_request(platform.request(clock=clock))
    clock.advance(301)
    platform.fail[JWKS] = OSError("down")
    request = platform.request(clock=clock)
    rotated = IncomingRequest(
        method=request.method, path=request.path, headers={**request.headers, "x-fs-key-id": "new"}
    )
    assert refused(client, rotated).code == ErrorCode.UNKNOWN_KEY_ID
    del platform.fail[JWKS]
    clock.advance(6)
    calls = platform.count(JWKS)
    refused(client, rotated)
    assert platform.count(JWKS) == calls + 1


def test_a_request_too_old_for_any_configuration_costs_no_platform_call(
    platform: Platform, client: Client, clock: Clock
) -> None:
    stale = platform.request(clock=clock)
    clock.advance(306)
    assert refused(client, stale).code == ErrorCode.EXPIRED_SIGNATURE
    assert platform.calls == []


def test_verification_windows_are_never_longer_than_ids_are_remembered(
    platform: Platform, client: Client, clock: Clock
) -> None:
    platform.overrides["verification"] = {"replayWindowSeconds": 10**30, "clockSkewSeconds": 900}
    request = platform.request(clock=clock)
    client.verify_request(request)
    config = client._bootstrap.get()
    assert (config.replay_window_seconds, config.clock_skew_seconds) == (300, 5)
    platform.overrides["verification"] = {"replayWindowSeconds": 60}
    assert platform.client(_now=clock)._bootstrap.get().replay_window_seconds == 60


def test_secrets_stay_out_of_reprs(platform: Platform, client: Client, clock: Clock) -> None:
    from farthershore_backend import HTTPRequest

    request = platform.request(clock=clock)
    client.verify_request(request)
    shown = repr(request) + repr(client._bootstrap.get()) + repr(client)
    shown += repr(HTTPRequest("GET", "http://x", headers={"Authorization": "Bearer hidden-key"}))
    assert platform.secret_key not in shown
    assert "hidden-key" not in shown
    assert request.headers["x-fs-signature"] not in shown
