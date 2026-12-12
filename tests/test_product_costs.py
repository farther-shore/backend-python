"""Product cost wire vectors and exact unit economics helpers."""

import hashlib
import json
from typing import Any

import pytest

from conftest import load
from farthershore_backend import _product_costs as pc
from farthershore_backend import _product_events as pe
from farthershore_backend import _wire
from farthershore_backend._product_costs import ProductCostError
from farthershore_backend._usage import dumps
from farthershore_backend._vocabulary import ProductCostErrorCode

VECTORS = load("product-costs.json")


@pytest.mark.parametrize("case", VECTORS["cases"], ids=lambda case: case["name"])
def test_product_cost_contract_cases(case: Any) -> None:
    def validate() -> None:
        schema = case["schema"]
        if schema == "inBand":
            pc.validate_envelope(case["input"])
        elif schema == "batch":
            pe.validate_envelope(case["input"], batch=True)
        elif schema == "response":
            pe.validate_response(case["input"])
        elif schema == "batchCost":
            pc.validate_cost(case["input"], batch=True)
        elif schema == "cost":
            pc.validate_cost(case["input"])
        else:
            pytest.fail(f"Unknown cost vector schema {schema}")

    if case["valid"]:
        validate()
    else:
        with pytest.raises((ProductCostError, pe.ProductEventError)) as error:
            validate()
        assert str(error.value)
    if "expectedBytes" in case:
        measured = case["input"]
        if case["schema"] == "inBand":
            measured = measured["costs"]
        assert pe.size(measured) == case["expectedBytes"]


@pytest.mark.parametrize("case", VECTORS["idDerivation"])
def test_product_cost_id_vectors(case: Any) -> None:
    canonical = pc.v.PRODUCT_COST_ID_DOMAIN + pe.compact([case["category"], case["dedupeKey"]])
    assert canonical == case["canonical"]
    assert hashlib.sha256(canonical.encode()).hexdigest() == case["sha256Hex"]
    assert pc.derive_product_cost_id(case["category"], case["dedupeKey"]) == case["expectedId"]
    assert pc.derive_product_cost_id(case["category"], case["dedupeKey"]) != (
        pe.derive_product_event_id(case["category"], case["dedupeKey"])
    )


@pytest.mark.parametrize("case", VECTORS["amountMicros"])
def test_product_cost_amount_micros_vectors(case: Any) -> None:
    assert pc.cost_amount_micros(case["amount"]) == case["expectedMicros"]


@pytest.mark.parametrize("case", VECTORS["pricingBasis"])
def test_product_cost_pricing_basis_vectors(case: Any) -> None:
    assert pc.cost_pricing_basis(case["cost"]) == case["basis"]
    assert list(pc.cost_quantity_slots(case["cost"])) == case["slots"]


@pytest.mark.parametrize("payload", VECTORS["headerEncoding"]["payloads"])
def test_product_cost_header_encoding(payload: Any) -> None:
    body = dumps(payload)
    assert all(byte <= 126 for byte in body)
    assert json.loads(body) == payload
    secret = VECTORS["headerEncoding"]["secret"]
    assert _wire.hmac_base64url(body, secret) == _wire.hmac_base64url(
        body.decode("latin1").encode(), secret
    )


def test_product_cost_factory_snapshots_and_deduplicates() -> None:
    factory = pc.CostFactory()
    quantities = {"input_tokens": 2}
    first = factory.create("inference.tokens", quantities=quantities, at=0, dedupe_key="retry")
    quantities["input_tokens"] = 99
    assert first["quantities"] == {"input_tokens": 2}
    assert first["at"] == 0
    assert (
        first["id"]
        == factory.create("inference.tokens", amount="0", currency="USD", dedupe_key="retry")["id"]
    )


@pytest.mark.parametrize(
    "options,code",
    [
        ({"quantities": {}}, ProductCostErrorCode.INVALID_COST_QUANTITY),
        ({"quantities": {"a": True}}, ProductCostErrorCode.INVALID_COST_QUANTITY),
        ({"quantities": {"a": float("nan")}}, ProductCostErrorCode.INVALID_COST_QUANTITY),
        ({"quantities": {"a": float("inf")}}, ProductCostErrorCode.INVALID_COST_QUANTITY),
        ({"quantities": {"a": 10**1000}}, ProductCostErrorCode.INVALID_COST_QUANTITY),
        ({"quantities": {"a": -1}}, ProductCostErrorCode.INVALID_COST_QUANTITY),
        ({"amount": "1.0000001", "currency": "USD"}, ProductCostErrorCode.INVALID_COST_AMOUNT),
        (
            {"amount": "9007199254.740992", "currency": "USD"},
            ProductCostErrorCode.INVALID_COST_AMOUNT,
        ),
        ({"amount": "1"}, ProductCostErrorCode.INVALID_COST_CURRENCY),
        ({"currency": "USD"}, ProductCostErrorCode.INVALID_COST_CURRENCY),
        ({"quantities": {"a": 1}, "at": True}, ProductCostErrorCode.INVALID_COST_TIME),
        ({"quantities": {"a": 1}, "dedupe_key": 1}, ProductCostErrorCode.INVALID_COST_ID),
        ({"quantities": {"a": 1}, "provider": "\ufeffx"}, ProductCostErrorCode.INVALID_BATCH),
    ],
)
def test_product_cost_factory_typed_teaching_errors(options: Any, code: Any) -> None:
    with pytest.raises(ProductCostError) as error:
        pc.CostFactory().create("a", **options)
    assert error.value.code == code
    assert str(error.value)


def test_product_cost_factory_monotonic_ids_clock_and_overflow(monkeypatch: Any) -> None:
    monkeypatch.setattr(pe.time, "time_ns", lambda: 1000000)
    monkeypatch.setattr(pe.secrets, "randbits", lambda _: 0)
    factory = pc.CostFactory()
    first = factory.create("a", quantities={"a": 0})["id"]
    monkeypatch.setattr(pe.time, "time_ns", lambda: 0)
    assert factory.create("a", quantities={"a": 0})["id"] > first
    factory.random = (1 << 80) - 1
    with pytest.raises(ProductCostError) as error:
        factory.create("a", quantities={"a": 0})
    assert error.value.code == ProductCostErrorCode.INVALID_COST_ID


def test_product_cost_invalid_huge_decimal_is_typed() -> None:
    with pytest.raises(ProductCostError) as error:
        pc.cost_amount_micros("1" * 10000)
    assert error.value.code == ProductCostErrorCode.INVALID_COST_AMOUNT


def test_product_cost_id_surrogates_and_code_point_sort() -> None:
    assert pc.derive_product_cost_id("a", "\ud83d\ude00") == pc.derive_product_cost_id("a", "😀")
    cost = {"quantities": {"\ue000": 1, "😀": 2}}
    assert pc.cost_pricing_basis(cost) == "quantities:\ue000,😀"
    assert pc.cost_quantity_slots(cost) == (1, 2, None, None)


def test_product_cost_factory_accepts_readonly_mapping_snapshot() -> None:
    from types import MappingProxyType

    quantities = {"tokens": 1}
    cost = pc.CostFactory().create("a", quantities=MappingProxyType(quantities))
    quantities["tokens"] = 99
    assert cost["quantities"] == {"tokens": 1}
