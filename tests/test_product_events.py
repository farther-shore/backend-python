"""Shared contract vectors and Python analytics integration."""

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from conftest import load
from farthershore_backend import HTTPResponse, Usage, _wire
from farthershore_backend import _product_events as events
from farthershore_backend import _product_events as pe
from farthershore_backend._product_events import ProductEventError
from farthershore_backend._usage import dumps
from farthershore_backend._vocabulary import ProductEventErrorCode as C
from test_usage import verified

VECTORS = load("product-events.json")


@pytest.mark.parametrize("case", VECTORS["cases"], ids=lambda c: c["name"])
def test_product_event_contract_cases(case: Any) -> None:
    def validate() -> None:
        if case["schema"] == "response":
            pe.validate_response(case["input"])
        else:
            pe.validate_envelope(case["input"], batch=case["schema"] == "batch")

    if case["valid"]:
        validate()
    else:
        with pytest.raises(ProductEventError) as error:
            validate()
        assert error.value.code in set(C)
        assert str(error.value)
    if "expectedBytes" in case:
        measured = case["input"]
        if case["schema"] == "inBand":
            measured = measured["events"]
        assert pe.size(measured) == case["expectedBytes"]


@pytest.mark.parametrize("case", VECTORS["idDerivation"])
def test_product_event_id_vectors(case: Any) -> None:
    assert pe.derive_product_event_id(case["name"], case["dedupeKey"]) == case["expectedId"]


@pytest.mark.parametrize("case", VECTORS["signedBatches"])
def test_product_event_signed_batch_vectors(case: Any) -> None:
    batch = pe.sign_body(case["bodyUtf8"], secret_key=case["secret"])
    assert batch.body == case["bodyUtf8"]
    assert dict(batch.headers) == case["expectedHeaders"]
    assert batch.headers["x-fs-events-signature"] == case["expectedSignatureB64Url"]
    assert (
        _wire.decode_base64url(batch.headers["x-fs-events-signature"]).hex()
        == case["expectedSignatureHex"]
    )
    key = _wire.public_key_from_jwk(
        {"kty": "OKP", "crv": "Ed25519", "x": case["usageSigningPublicKey"]}
    )
    assert _wire.verify(case["signingInput"], batch.headers["x-fs-events-signature"], key)


@pytest.mark.parametrize("case", load("key-derivation.json")["vectors"])
def test_product_event_key_derivation(case: Any) -> None:
    seed = pe.usage_signing_seed(case["secret"])
    assert seed.hex() == case["usageSigningSeed"]
    key = pe.Ed25519PrivateKey.from_private_bytes(seed)
    assert (
        _wire.encode_base64url(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
        == case["usageSigningPublicKey"]
    )


@pytest.mark.parametrize("payload", VECTORS["headerEncoding"]["payloads"])
def test_product_event_header_encoding(payload: Any) -> None:
    body = dumps(payload)
    assert all(byte <= 126 for byte in body)
    assert json.loads(body) == payload
    secret = VECTORS["headerEncoding"]["secret"]
    signature = _wire.hmac_base64url(body, secret)
    assert signature == _wire.hmac_base64url(body.decode("latin1").encode("utf8"), secret)


def test_product_event_header_escapes_del_and_surrogates() -> None:
    value = {"path": "/café/😀/\x7f/\ud800"}
    assert json.loads(dumps(value)) == value
    assert all(byte <= 126 for byte in dumps(value))


def test_track_and_report_share_response(platform: Any, client: Any, clock: Any) -> None:
    ctx, state = verified(platform, client, clock)
    props = {"label": "Café 😀"}
    ctx._track("report.exported", props, dedupe_key="retry", at=0)
    props["label"] = "changed"
    ctx.report(Usage(meter="calls", values={"calls": 1}))
    ctx._track("report.exported", dedupe_key="retry")
    headers = state.start()
    payload = json.loads(headers["x-fs-metering"])
    assert payload["eventsVersion"] == 1
    assert payload["events"][0]["properties"]["label"] == "Café 😀"
    assert payload["events"][0]["at"] == 0
    assert payload["events"][0]["id"] == payload["events"][1]["id"]
    assert len(payload["measurements"]) == 1
    assert headers["x-fs-metering-sig"] == _wire.hmac_base64url(
        headers["x-fs-metering"].encode(), platform.secret_key
    )
    assert platform.reports == []
    with pytest.raises(ProductEventError, match="headers are closed"):
        ctx._track("report.exported")


def test_track_count_atomic_failure(platform: Any, client: Any, clock: Any) -> None:
    ctx, state = verified(platform, client, clock)
    for _ in range(20):
        ctx._track("a")
    with pytest.raises(ProductEventError) as error:
        ctx._track("a")
    assert error.value.code == C.TOO_MANY_EVENTS
    ctx.report(Usage(meter="calls", values={"calls": 1}))
    assert len(json.loads(state.start()["x-fs-metering"])["events"]) == 20


def test_track_byte_boundary_atomic_failure(platform: Any, client: Any, clock: Any) -> None:
    ctx, state = verified(platform, client, clock)
    case = next(c for c in VECTORS["cases"] if c["name"] == "inband-bytes-8192")
    # ULIDs have fixed length, so generated IDs preserve the exact byte boundary.
    for event in case["input"]["events"]:
        ctx._track(event["name"], event.get("properties"), at=event.get("at"))
    assert pe.size(ctx._reporter._analytics.events) == 8192
    with pytest.raises(ProductEventError) as error:
        ctx._track("a")
    assert error.value.code == C.EVENTS_TOO_LARGE
    ctx.report(Usage(meter="calls", values={"calls": 1}))
    assert pe.size(json.loads(state.start()["x-fs-metering"])["events"]) == 8192


def test_track_discard_and_no_response(platform: Any, client: Any, clock: Any) -> None:
    ctx, state = verified(platform, client, clock)
    ctx._track("a")
    ctx.discard()
    ctx.report(Usage(meter="calls", values={"calls": 1}))
    assert "events" not in json.loads(state.start()["x-fs-metering"])
    ctx, _ = verified(platform, client, clock, response=None)
    with pytest.raises(ProductEventError, match=r"events\.sign"):
        ctx._track("a")


def test_ulids_monotonic_and_concurrent(
    platform: Any, client: Any, clock: Any, monkeypatch: Any
) -> None:
    monkeypatch.setattr(pe.time, "time_ns", lambda: 1750000000000000000)
    ctx, state = verified(platform, client, clock)
    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(lambda _: ctx._track("a"), range(20)))
    ctx.report(Usage(meter="calls", values={"calls": 1}))
    ids = [e["id"] for e in json.loads(state.start()["x-fs-metering"])["events"]]
    assert ids == sorted(set(ids))
    assert len(ids) == 20


@pytest.mark.parametrize(
    "properties,code",
    [
        ({"x": float("nan")}, C.INVALID_EVENT_PROPERTY),
        ({"x": float("inf")}, C.INVALID_EVENT_PROPERTY),
        ({"😀" * 65: True}, C.INVALID_EVENT_PROPERTY),
        ({"x": "😀" * 129}, C.INVALID_EVENT_PROPERTY),
    ],
)
def test_track_typed_property_errors(properties: Any, code: Any) -> None:
    with pytest.raises(ProductEventError) as error:
        pe.EventFactory().create("a", properties)
    assert error.value.code == code


def test_sign_and_send_exact_bytes() -> None:
    batch = events.sign(
        [{"name": "a", "customer": "sub_1", "dedupe_key": "retry", "at": 0}],
        secret_key="test-secret",
        now=123,
    )
    assert json.loads(batch.body)["issuedAt"] == 123
    assert "test-secret" not in str(batch.headers)
    result = {"accepted": 1, "rejected": [], "quarantined": 0}

    def http(request: Any) -> HTTPResponse:
        assert request.url == "https://gateway.example/v1/events"
        assert request.body == batch.body.encode()
        assert request.headers == batch.headers
        assert request.method == "POST"
        return HTTPResponse(status=202, body=json.dumps(result).encode())

    assert events.send(batch, gateway_url="https://gateway.example/", http_client=http) == result
    for response in [
        HTTPResponse(status=500),
        HTTPResponse(status=202, body=b"oops"),
        HTTPResponse(status=202, body=b"{}"),
    ]:
        with pytest.raises(ProductEventError):
            events.send(
                batch,
                gateway_url="https://gateway.example",
                http_client=lambda _, response=response: response,
            )


def test_sign_limits_and_input_errors() -> None:
    item = {"name": "a", "customer": "s"}
    assert len(json.loads(events.sign([item] * 500, secret_key="s").body)["events"]) == 500
    with pytest.raises(ProductEventError) as error:
        events.sign([item] * 501, secret_key="s")
    assert error.value.code == C.TOO_MANY_EVENTS
    for inputs in [[{"name": "a", "customer": ""}], [{"name": "a", "customer": "s", "extra": 1}]]:
        with pytest.raises(ProductEventError):
            events.sign(inputs, secret_key="s")
    for key in ["", None]:
        with pytest.raises(ProductEventError):
            events.sign([], secret_key=key)


def test_track_invalid_options() -> None:
    factory = pe.EventFactory()
    for options, code in [
        ({"at": -1}, C.INVALID_EVENT_TIME),
        ({"at": True}, C.INVALID_EVENT_TIME),
        ({"dedupe_key": 1}, C.INVALID_EVENT_ID),
    ]:
        with pytest.raises(ProductEventError) as error:
            factory.create("a", **options)
        assert error.value.code == code
    with pytest.raises(ProductEventError) as error:
        factory.create("A")
    assert error.value.code == C.INVALID_EVENT_NAME


@pytest.mark.parametrize(
    "value,expected",
    [
        (1.0, "1"),
        (-0.0, "0"),
        (1e-6, "0.000001"),
        (1e-7, "1e-7"),
        (1e20, "100000000000000000000"),
        (1e21, "1e+21"),
        (1.25, "1.25"),
        (9007199254740993, "9007199254740992"),
        (123456789012345678901, "123456789012345680000"),
    ],
)
def test_compact_numbers_match_ecmascript(value: float, expected: str) -> None:
    assert pe.compact(value) == expected


def test_id_lone_surrogate_and_explicit_pair() -> None:
    assert pe.derive_product_event_id("a", "\ud83d\ude00") == pe.derive_product_event_id("a", "😀")
    assert pe.compact(["\ud800"]) == '["\\ud800"]'


def test_public_sign_byte_boundary() -> None:
    for name in ["batch-bytes-262144", "batch-bytes-262145"]:
        case = next(c for c in VECTORS["cases"] if c["name"] == name)
        inputs = [
            {key: value for key, value in event.items() if key != "id"}
            for event in case["input"]["events"]
        ]
        if case["valid"]:
            batch = events.sign(inputs, secret_key="s", now=case["input"]["issuedAt"])
            assert len(batch.body.encode()) == 262144
        else:
            with pytest.raises(ProductEventError) as error:
                events.sign(inputs, secret_key="s", now=case["input"]["issuedAt"])
            assert error.value.code == C.EVENTS_TOO_LARGE


def test_ulid_clock_rollback_exhaustion_and_isolation(monkeypatch: Any) -> None:
    monkeypatch.setattr(pe.time, "time_ns", lambda: 1000000)
    monkeypatch.setattr(pe.secrets, "randbits", lambda _: 0)
    factory = pe.EventFactory()
    first = factory.create("a")["id"]
    monkeypatch.setattr(pe.time, "time_ns", lambda: 0)
    assert factory.create("a")["id"] > first
    factory.random = (1 << 80) - 1
    with pytest.raises(ProductEventError) as error:
        factory.create("a")
    assert error.value.code == C.INVALID_EVENT_ID
    other = pe.EventFactory()
    assert other.create("a")["id"] == pe.encode_id(0)


def test_ecmascript_trim_rules_and_mapping_properties() -> None:
    from types import MappingProxyType

    pe.EventFactory().create("a", MappingProxyType({"\x85": True}))
    with pytest.raises(ProductEventError) as error:
        pe.EventFactory().create("a", {"\ufeffkey": True})
    assert error.value.code == C.INVALID_EVENT_PROPERTY
    with pytest.raises(ProductEventError) as error:
        events.sign([{"name": "a", "customer": "\ufeffsub"}], secret_key="s")
    assert error.value.code == C.MISSING_CUSTOMER


def test_sign_requires_explicit_customer() -> None:
    with pytest.raises(ProductEventError) as error:
        events.sign([{"name": "a"}], secret_key="s")
    assert error.value.code == C.MISSING_CUSTOMER


def test_events_only_preserves_post_stream_delivery(
    platform: Any, client: Any, clock: Any, caplog: Any
) -> None:
    import logging

    caplog.set_level(logging.WARNING, logger="farthershore_backend")
    ctx, state = verified(platform, client, clock)
    ctx._track("a")
    assert state.start() == {}
    ctx.finish()
    ctx.finish()
    assert ctx.report(Usage(meter="calls", values={"calls": 3})).transport == "post_stream"
    assert len(platform.reports) == 1
    assert len(caplog.messages) == 1
    assert "analytics events" in caplog.messages[0]
    with pytest.raises(ProductEventError, match=r"events\.sign"):
        ctx._track("b")


def test_pending_events_ride_later_in_band_usage_without_capability(
    platform: Any, client: Any, clock: Any, caplog: Any
) -> None:
    import logging

    caplog.set_level(logging.WARNING, logger="farthershore_backend")
    ctx, state = verified(platform, client, clock)
    ctx._track("a")
    assert state._pending == {}
    ctx.report(Usage(meter="calls", values={"calls": 3}))
    ctx._track("b")
    payload = json.loads(state.start()["x-fs-metering"])
    assert [event["name"] for event in payload["events"]] == ["a", "b"]
    assert payload["measurements"] == [{"meter": "calls", "values": {"calls": 3}}]
    ctx.finish()
    assert caplog.messages == []


def test_tracking_after_post_stream_matches_usage_only_delivery(
    platform: Any, client: Any, clock: Any, caplog: Any
) -> None:
    import logging

    caplog.set_level(logging.WARNING, logger="farthershore_backend")
    for track in [False, True]:
        ctx, state = verified(platform, client, clock)
        state.start()
        assert ctx.report(Usage(meter="calls", values={"calls": 3})).transport == "post_stream"
        if track:
            with pytest.raises(ProductEventError, match=r"events\.sign"):
                ctx._track("a")
            with pytest.raises(ProductEventError, match=r"events\.send"):
                ctx._track("b")
        ctx.finish()
    assert len(platform.reports) == 2
    assert platform.reports[0].usage == platform.reports[1].usage
    assert platform.reports[0].units_consumed == platform.reports[1].units_consumed
    assert caplog.messages == []


def test_unsent_analytics_logger_failure_does_not_break_response(
    platform: Any, client: Any, clock: Any, monkeypatch: Any
) -> None:
    def fail(message: str) -> None:
        raise RuntimeError("logger failed")

    monkeypatch.setattr(client._logger, "warning", fail)
    ctx, state = verified(platform, client, clock)
    ctx._track("a")
    state.start()
    ctx.finish()
    ctx.finish()
    with pytest.raises(ProductEventError, match=r"events\.sign"):
        ctx._track("b")


@pytest.mark.parametrize("case", VECTORS["numberSerialization"])
def test_shared_number_serialization(case: Any) -> None:
    value = json.loads(case["input"])
    assert pe.compact(value) == case["expected"]
    assert dumps(value).decode("ascii") == case["expected"]


def test_generated_analytics_number_bodies(platform: Any, client: Any, clock: Any) -> None:
    ctx, state = verified(platform, client, clock)
    properties = {"integral": 1.0, "tiny": 1e-7, "large": 123456789012345680000}
    ctx._track("a", properties, dedupe_key="number", at=0)
    ctx._cost("inference", quantities={"tokens": 100.0}, dedupe_key="number", at=0)
    ctx.report(Usage(meter="calls", values={"calls": 1}))
    header = state.start()["x-fs-metering"]
    assert '"properties":{"integral":1,"tiny":1e-7,"large":123456789012345680000}' in header
    assert '"quantities":{"tokens":100}' in header
    batch = events.sign(
        [
            {
                "name": "a",
                "properties": properties,
                "dedupe_key": "number",
                "at": 0,
                "customer": "sub_1",
            }
        ],
        secret_key=platform.secret_key,
        now=0,
    )
    assert '"properties":{"integral":1,"tiny":1e-7,"large":123456789012345680000}' in batch.body


# The binary64 rounding midpoint above the largest finite double is 2**970 past it.
_MAX_DOUBLE_INT = int(sys.float_info.max)
_ROUNDING_MIDPOINT = _MAX_DOUBLE_INT + 2**970


@pytest.mark.parametrize(
    "value",
    [_MAX_DOUBLE_INT + 1, _ROUNDING_MIDPOINT - 1, -(_ROUNDING_MIDPOINT - 1)],
)
def test_integers_that_round_to_a_finite_double_are_valid(value: int) -> None:
    pe.valid_properties({"value": value})


@pytest.mark.parametrize("value", [10**400, -(10**400), _ROUNDING_MIDPOINT, -_ROUNDING_MIDPOINT])
def test_huge_integer_property_is_typed(value: int) -> None:
    with pytest.raises(ProductEventError) as error:
        pe.valid_properties({"value": value})
    assert error.value.code == C.INVALID_EVENT_PROPERTY


@pytest.mark.parametrize("number", ["1700000000000.0", "1.7e12", "9007199254740990.9"])
@pytest.mark.parametrize(
    "field", ["issuedAt", "event_at", "cost_at", "eventsVersion", "costsVersion"]
)
def test_exact_body_integer_number_spellings(number: str, field: str) -> None:
    body = (
        '{"eventsVersion":1,"issuedAt":0,"events":[{"id":"00000000000000000000000000",'
        '"name":"job.completed","customer":"sub_1","at":0}],"costsVersion":1,"costs":['
        '{"id":"00000000000000000000000000","category":"inference.tokens",'
        '"customer":"sub_1","at":0,"quantities":{"tokens":1.0}}]}'
    )
    if field == "issuedAt":
        body = body.replace('"issuedAt":0', '"issuedAt":' + number)
    elif field == "event_at":
        body = body.replace('"at":0', '"at":' + number, 1)
    elif field == "cost_at":
        body = body.replace('"at":0,"quantities"', '"at":' + number + ',"quantities"')
    else:
        body = body.replace('"' + field + '":1', '"' + field + '":1.0')
    batch = pe.sign_body(body, secret_key="s")
    assert batch.body == body
    key = pe.Ed25519PrivateKey.from_private_bytes(pe.usage_signing_seed("s")).public_key()
    key.verify(
        _wire.decode_base64url(batch.headers[pe.v.PRODUCT_EVENTS_SIGNATURE]),
        (pe.v.PRODUCT_EVENTS_SIGNING_DOMAIN + body).encode(),
    )


@pytest.mark.parametrize(
    "number", ["1700000000000.5", "1.5", "9007199254740992", "true", '"1"', "null", "-1"]
)
@pytest.mark.parametrize("field", ["issuedAt", "event_at", "cost_at"])
def test_exact_body_invalid_integer_number_codes(number: str, field: str) -> None:
    from farthershore_backend._product_costs import ProductCostError

    body = (
        '{"eventsVersion":1,"issuedAt":0,"events":[{"id":"00000000000000000000000000",'
        '"name":"job.completed","customer":"sub_1","at":0}],"costsVersion":1,"costs":['
        '{"id":"00000000000000000000000000","category":"inference.tokens",'
        '"customer":"sub_1","at":0,"quantities":{"tokens":1}}]}'
    )
    if field == "issuedAt":
        body = body.replace('"issuedAt":0', '"issuedAt":' + number)
    elif field == "event_at":
        body = body.replace('"at":0', '"at":' + number, 1)
    else:
        body = body.replace('"at":0,"quantities"', '"at":' + number + ',"quantities"')
    with pytest.raises((ProductEventError, ProductCostError)) as error:
        pe.sign_body(body, secret_key="s")
    if field == "cost_at":
        assert error.value.code == pe.v.ProductCostErrorCode.INVALID_COST_TIME
    else:
        assert error.value.code == C.INVALID_EVENT_TIME
