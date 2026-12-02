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
