"""The SDK's fixed words match the vocabulary every backend SDK shares."""

from __future__ import annotations

import pytest

import farthershore_backend
from conftest import load
from farthershore_backend import (
    SECRET_KEY_ENV,
    WEBHOOK_PATH,
    ErrorCode,
    status_for_code,
)

VOCABULARY = load("vocabulary.json")
CODES = {
    code: status
    for group in VOCABULARY["errorCodes"].values()
    for code, status in group["codes"].items()
}


def test_every_error_code_exists_with_its_status() -> None:
    assert {code.value for code in ErrorCode} == set(CODES)
    for code in ErrorCode:
        assert status_for_code(code) == CODES[code.value], code


@pytest.mark.parametrize("name", sorted(VOCABULARY["valueSets"]))
def test_every_value_set_has_exactly_its_members(name: str) -> None:
    value_set = getattr(farthershore_backend, name)
    expected = VOCABULARY["valueSets"][name]["values"]
    assert {member.name: member.value for member in value_set} == expected


def test_the_environment_variable_and_the_webhook_path() -> None:
    assert VOCABULARY["environmentVariables"]["SECRET_KEY"] == SECRET_KEY_ENV
    assert VOCABULARY["paths"]["WEBHOOK"] == WEBHOOK_PATH


@pytest.mark.parametrize("name", sorted(VOCABULARY["analyticsErrorCodes"]))
def test_analytics_error_codes_match(name: str) -> None:
    from farthershore_backend import _vocabulary

    assert name not in farthershore_backend.__all__
    codes = getattr(_vocabulary, name)
    assert {member.name: member.value for member in codes} == VOCABULARY["analyticsErrorCodes"][
        name
    ]["values"]


def test_analytics_limits_match() -> None:
    from farthershore_backend import _vocabulary as v

    assert VOCABULARY["analyticsLimits"]["productEvents"] == {
        "inBandCount": v.PRODUCT_EVENT_IN_BAND_COUNT,
        "inBandBytes": v.PRODUCT_EVENT_IN_BAND_BYTES,
        "batchCount": v.PRODUCT_EVENT_BATCH_COUNT,
        "batchBytes": v.PRODUCT_EVENT_BATCH_BYTES,
        "nameChars": v.PRODUCT_EVENT_NAME_CHARS,
        "propertyKeyChars": v.PRODUCT_EVENT_PROPERTY_KEY_CHARS,
        "propertyStringChars": v.PRODUCT_EVENT_PROPERTY_STRING_CHARS,
        "propertiesBytes": v.PRODUCT_EVENT_PROPERTIES_BYTES,
    }
    assert VOCABULARY["analyticsLimits"]["productCosts"] == {
        "inBandCount": v.PRODUCT_COST_IN_BAND_COUNT,
        "inBandBytes": v.PRODUCT_COST_IN_BAND_BYTES,
        "batchCount": v.PRODUCT_COST_BATCH_COUNT,
        "batchBytes": v.PRODUCT_COST_BATCH_BYTES,
        "categoryChars": v.PRODUCT_COST_CATEGORY_CHARS,
        "providerChars": v.PRODUCT_COST_PROVIDER_CHARS,
        "modelChars": v.PRODUCT_COST_MODEL_CHARS,
        "quantityKeyChars": v.PRODUCT_COST_QUANTITY_KEY_CHARS,
        "quantityCount": v.PRODUCT_COST_QUANTITY_COUNT,
        "requestIdChars": v.PRODUCT_COST_REQUEST_ID_CHARS,
    }


def test_analytics_errors_share_the_public_error_root() -> None:
    from farthershore_backend import FartherShoreError
    from farthershore_backend._product_costs import ProductCostError
    from farthershore_backend._product_events import ProductEventError
    from farthershore_backend._vocabulary import ProductCostErrorCode, ProductEventErrorCode

    for error in (
        ProductEventError(ProductEventErrorCode.INVALID_BATCH, "invalid"),
        ProductCostError(ProductCostErrorCode.INVALID_BATCH, "invalid"),
    ):
        assert isinstance(error, FartherShoreError)
        assert isinstance(error, ValueError)
        assert error.status is None
