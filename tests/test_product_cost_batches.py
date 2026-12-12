"""Costs share the events signing and transport protocol."""

import json
from typing import Any

import pytest

from conftest import load
from farthershore_backend import HTTPResponse, _wire
from farthershore_backend import _product_events as events
from farthershore_backend import _product_events as pe
from farthershore_backend._product_events import ProductEventError

VECTORS = load("product-costs.json")


@pytest.mark.parametrize("case", VECTORS["signedBatches"])
def test_product_cost_signed_batch_vectors(case: Any) -> None:
    batch = pe.sign_body(case["bodyUtf8"], secret_key=case["secret"])
    assert batch.body == case["bodyUtf8"]
    assert dict(batch.headers) == case["expectedHeaders"]
    signature = batch.headers["x-fs-events-signature"]
    assert signature == case["expectedSignatureB64Url"]
    assert _wire.decode_base64url(signature).hex() == case["expectedSignatureHex"]
    key = _wire.public_key_from_jwk(
        {"kty": "OKP", "crv": "Ed25519", "x": case["usageSigningPublicKey"]}
    )
    assert _wire.verify(case["signingInput"], signature, key)


def test_cost_batch_public_sign_matches_node_body_order() -> None:
    batch = events.sign(
        [{"name": "job.completed", "customer": "sub_1", "dedupe_key": "event"}],
        secret_key="s",
        now=123,
        costs=[
            {
                "category": "inference.tokens",
                "customer": "sub_1",
                "request_id": "request_1",
                "provider": "vendor",
                "model": "model",
                "quantities": {"input_tokens": 1},
                "amount": "0.000001",
                "currency": "USD",
                "at": 0,
                "dedupe_key": "cost",
            }
        ],
    )
    assert batch.body == (
        '{"eventsVersion":1,"events":[{"id":"5WE5079K5HWWZGK1VZSV6VZ9AS",'
        '"name":"job.completed","customer":"sub_1"}],"issuedAt":123,"costsVersion":1,'
        '"costs":[{"id":"22WYQ180JW2FW6M98ENKGX3K1M","category":"inference.tokens",'
        '"provider":"vendor","model":"model","quantities":{"input_tokens":1},'
        '"amount":"0.000001","currency":"USD","at":0,"customer":"sub_1",'
        '"requestId":"request_1"}]}'
    )
    assert list(json.loads(batch.body)) == [
        "eventsVersion",
        "events",
        "issuedAt",
        "costsVersion",
        "costs",
    ]
    cost = json.loads(batch.body)["costs"][0]
    assert list(cost) == [
        "id",
        "category",
        "provider",
        "model",
        "quantities",
        "amount",
        "currency",
        "at",
        "customer",
        "requestId",
    ]
    assert cost["requestId"] == "request_1"
    assert "dedupe_key" not in cost
    assert "costs" not in json.loads(events.sign([], secret_key="s", now=123).body)
    assert json.loads(events.sign([], secret_key="s", now=123, costs=[]).body)["costs"] == []


def test_cost_batch_response_round_trip() -> None:
    batch = events.sign([], secret_key="s", costs=[])
    result = {
        "accepted": 0,
        "quarantined": 0,
        "rejected": [],
        "costs": {
            "accepted": 1,
            "rejected": [{"index": 1, "code": "invalid_cost_amount", "message": "Fix amount"}],
        },
    }

    def http(request: Any) -> HTTPResponse:
        assert request.body == batch.body.encode()
        assert request.headers == batch.headers
        return HTTPResponse(status=202, body=json.dumps(result).encode())

    assert events.send(batch, gateway_url="https://gateway.example", http_client=http) == result
    for invalid in [
        None,
        {},
        {"accepted": 0, "rejected": [{"index": 0, "code": "bad", "message": "x"}]},
    ]:
        with pytest.raises(ProductEventError):
            pe.validate_response({**result, "costs": invalid})


def test_cost_batch_count_and_customer_limits() -> None:
    from farthershore_backend._product_costs import ProductCostError

    item = {"category": "a", "customer": "s", "amount": "1", "currency": "USD"}
    assert len(json.loads(events.sign([], costs=[item] * 500, secret_key="s").body)["costs"]) == 500
    with pytest.raises(ProductCostError) as error:
        events.sign([], costs=[item] * 501, secret_key="s")
    assert error.value.code == "too_many_costs"
    for fields in [{"customer": ""}, {"request_id": "x" * 129}, {"request_id": "😀" * 65}]:
        with pytest.raises(ProductCostError):
            events.sign([], costs=[{**item, **fields}], secret_key="s")
    assert json.loads(
        events.sign([], costs=[{**item, "request_id": "😀" * 64}], secret_key="s").body
    )["costs"]


@pytest.mark.parametrize("name", ["batch-bytes-262144", "batch-bytes-262145"])
def test_public_cost_batch_byte_boundary(name: str) -> None:
    case = next(case for case in VECTORS["cases"] if case["name"] == name)
    inputs = []
    for cost in case["input"]["costs"]:
        item = {key: value for key, value in cost.items() if key not in {"id", "requestId"}}
        if "requestId" in cost:
            item["request_id"] = cost["requestId"]
        inputs.append(item)
    kwargs = {"secret_key": "s", "now": case["input"]["issuedAt"], "costs": inputs}
    if case["valid"]:
        batch = events.sign([], **kwargs)
        assert len(batch.body.encode()) == 262144
    else:
        with pytest.raises(ProductEventError) as error:
            events.sign([], **kwargs)
        assert error.value.code == "events_too_large"
