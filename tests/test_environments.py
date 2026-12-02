from __future__ import annotations

import time
from dataclasses import replace
from typing import Any

import pytest

from conftest import Platform
from farthershore_backend import (
    ConfigurationError,
    Environment,
    EnvironmentSelector,
    ErrorCode,
    FartherShoreError,
    IncomingRequest,
    WebhookEvent,
    WebhookEventType,
)
from farthershore_backend.testing import member

ORG = member("org_1", "mem_1")


def request(platform: Platform, environment: Environment | None, **sign: Any) -> IncomingRequest:
    headers = platform.sign("POST", "/v1/records/rec_1", environment=environment, **sign)
    return IncomingRequest(method="POST", path="/v1/records/rec_1", headers=headers)


def refusal(platform: Platform, client: Any, environment: Environment | None) -> str:
    with pytest.raises(FartherShoreError) as caught:
        client.verify_request(request(platform, environment, caller=ORG))
    return caught.value.code


def deliver(client: Any, platform: Platform, environment: Environment | None) -> tuple[int, Any]:
    delivery = platform.sign_webhook(
        WebhookEventType.SUBSCRIPTION_CREATED,
        {"subscriptionId": "sub_1", "compiledPlanId": None},
        environment=environment,
        at=time.time(),
    )
    response = client.handle_webhook("POST", delivery.headers, delivery.body)
    return response.status, response.body.get("error")


def test_every_request_and_event_reaches_only_its_environments_store(platform: Platform) -> None:
    staging = platform.preview("staging", branch="release/next")
    feature = platform.preview("pr-12", branch="feature/search", name="PR 12")
    client = platform.client()
    stores: dict[str, list[tuple[str, str, str]]] = {"production": [], "staging": [], "pr-12": []}

    def store_for(environment: Environment) -> list[tuple[str, str, str]]:
        return stores[environment.slug]

    @client.on(WebhookEventType.SUBSCRIPTION_CREATED)
    def projected(event: WebhookEvent[Any]) -> None:
        store_for(event.environment).append(("event", event.environment.slug, "sub_1"))

    order = [None, staging, feature, staging, None, feature]
    for environment in order:
        context = client.verify_request(request(platform, environment, caller=ORG))
        assert context.principal is not None
        assert context.principal.org_id == "org_1"
        store_for(context.environment).append(("request", context.environment.slug, "rec_1"))
        assert deliver(client, platform, environment) == (200, None)
        public = client.verify_request(request(platform, environment))
        assert public.principal is None
        assert public.environment == context.environment

    for slug, rows in stores.items():
        assert rows == [("request", slug, "rec_1"), ("event", slug, "sub_1")] * 2

    label = client.verify_request(request(platform, feature, caller=ORG)).environment
    assert label == Environment(
        id="env_pr-12", slug="pr-12", name="PR 12", kind="preview", branch="feature/search"
    )
    assert label.is_production is False
    production = client.verify_request(request(platform, None, caller=ORG)).environment
    assert (production.id, production.slug, production.branch) == (None, "production", None)
    assert production.is_production is True


def test_a_production_only_key_refuses_previews(platform: Platform) -> None:
    staging = platform.preview("staging")
    platform.serve_only(platform.production)
    client = platform.client()
    assert client.verify_request(request(platform, None, caller=ORG)).environment.is_production
    assert refusal(platform, client, staging) == ErrorCode.ENVIRONMENT_MISMATCH
    assert deliver(client, platform, None) == (200, None)
    assert deliver(client, platform, staging) == (401, ErrorCode.ENVIRONMENT_MISMATCH)


def test_a_key_for_one_preview_refuses_production_and_other_previews(platform: Platform) -> None:
    staging = platform.preview("staging")
    feature = platform.preview("pr-12")
    platform.serve_only(staging)
    client = platform.client()
    assert client.verify_request(request(platform, staging, caller=ORG)).environment == staging
    assert refusal(platform, client, None) == ErrorCode.ENVIRONMENT_MISMATCH
    assert refusal(platform, client, feature) == ErrorCode.ENVIRONMENT_MISMATCH
    assert deliver(client, platform, staging) == (200, None)
    assert deliver(client, platform, None) == (401, ErrorCode.ENVIRONMENT_MISMATCH)
    assert deliver(client, platform, feature) == (401, ErrorCode.ENVIRONMENT_MISMATCH)


def test_an_environment_the_business_does_not_have_is_refused(platform: Platform) -> None:
    client = platform.client()
    ghost = Environment(id="env_ghost", slug="ghost", name="ghost", kind="preview")
    assert refusal(platform, client, ghost) == ErrorCode.ENVIRONMENT_UNKNOWN
    assert deliver(client, platform, ghost)[0] == 401


def test_an_event_label_that_contradicts_the_business_is_refused(platform: Platform) -> None:
    staging = platform.preview("staging", branch="release/next")
    feature = platform.preview("pr-12", branch="feature/search")
    client = platform.client()
    assert deliver(client, platform, staging) == (200, None)
    contradictions = [
        replace(platform.production, id=staging.id),
        replace(staging, slug=feature.slug),
        replace(staging, name=feature.name),
        replace(staging, branch=feature.branch),
        replace(staging, id=None),
    ]
    for label in contradictions:
        status, error = deliver(client, platform, label)
        assert status in (400, 401), label
        assert error in (ErrorCode.ENVIRONMENT_MISMATCH, ErrorCode.INVALID_ENVELOPE), label


def test_a_caller_signed_for_another_environment_is_refused(platform: Platform) -> None:
    staging = platform.preview("staging")
    client = platform.client()
    headers = platform.sign("POST", "/v1/records/rec_1", caller=ORG, environment=staging)
    production = platform.sign("POST", "/v1/records/rec_1", caller=ORG)
    headers["x-fs-context"] = production["x-fs-context"]
    with pytest.raises(FartherShoreError):
        client.verify_request(
            IncomingRequest(method="POST", path="/v1/records/rec_1", headers=headers)
        )


def test_a_client_serves_every_environment_of_its_key_by_default(platform: Platform) -> None:
    staging = platform.preview("staging")
    client = platform.client()
    for environment in (None, staging):
        assert client.verify_request(request(platform, environment, caller=ORG)).environment
        assert deliver(client, platform, environment) == (200, None)


def test_a_client_for_production_refuses_previews(platform: Platform) -> None:
    staging = platform.preview("staging")
    client = platform.client(environments=[EnvironmentSelector.production()])
    handled: list[str] = []
    client.on(WebhookEventType.SUBSCRIPTION_CREATED)(
        lambda event: handled.append(event.environment.slug)
    )
    assert client.verify_request(request(platform, None, caller=ORG)).environment.is_production
    assert refusal(platform, client, staging) == ErrorCode.ENVIRONMENT_MISMATCH
    assert deliver(client, platform, None) == (200, None)
    assert deliver(client, platform, staging) == (401, ErrorCode.ENVIRONMENT_MISMATCH)
    assert handled == ["production"]


@pytest.mark.parametrize("name", ["staging", "env_staging"])
def test_a_client_for_one_preview_refuses_the_rest(platform: Platform, name: str) -> None:
    staging = platform.preview("staging")
    feature = platform.preview("pr-12")
    client = platform.client(environments=[EnvironmentSelector.preview(name)])
    assert client.verify_request(request(platform, staging, caller=ORG)).environment == staging
    assert refusal(platform, client, None) == ErrorCode.ENVIRONMENT_MISMATCH
    assert refusal(platform, client, feature) == ErrorCode.ENVIRONMENT_MISMATCH
    assert deliver(client, platform, staging) == (200, None)
    assert deliver(client, platform, None) == (401, ErrorCode.ENVIRONMENT_MISMATCH)
    assert deliver(client, platform, feature) == (401, ErrorCode.ENVIRONMENT_MISMATCH)


def test_a_preview_named_production_never_matches_production(platform: Platform) -> None:
    impostor = platform.preview("production-copy")
    client = platform.client(environments=[EnvironmentSelector.preview("production")])
    assert refusal(platform, client, None) == ErrorCode.ENVIRONMENT_MISMATCH
    assert refusal(platform, client, impostor) == ErrorCode.ENVIRONMENT_MISMATCH
    assert deliver(client, platform, None) == (401, ErrorCode.ENVIRONMENT_MISMATCH)


def test_a_client_for_all_previews_refuses_production(platform: Platform) -> None:
    staging = platform.preview("staging")
    feature = platform.preview("pr-12")
    client = platform.client(environments=[EnvironmentSelector.all_previews()])
    for environment in (staging, feature):
        assert client.verify_request(request(platform, environment, caller=ORG)).environment
        assert deliver(client, platform, environment) == (200, None)
    assert refusal(platform, client, None) == ErrorCode.ENVIRONMENT_MISMATCH
    assert deliver(client, platform, None) == (401, ErrorCode.ENVIRONMENT_MISMATCH)


def test_production_and_one_preview_together(platform: Platform) -> None:
    staging = platform.preview("staging")
    feature = platform.preview("pr-12")
    client = platform.client(
        environments=[
            EnvironmentSelector.production(),
            EnvironmentSelector.preview("pr-12"),
            EnvironmentSelector.preview("not-created-yet"),
        ]
    )
    assert client.verify_request(request(platform, None, caller=ORG)).environment.is_production
    assert client.verify_request(request(platform, feature, caller=ORG)).environment == feature
    assert refusal(platform, client, staging) == ErrorCode.ENVIRONMENT_MISMATCH
    assert client.is_ready is True


@pytest.mark.parametrize(
    "value",
    [
        [],
        "staging",
        ["staging"],
        [EnvironmentSelector.production(), "staging"],
        EnvironmentSelector.production(),
    ],
)
def test_a_malformed_environment_list_is_refused_at_creation(
    platform: Platform, value: Any
) -> None:
    with pytest.raises(ConfigurationError, match="environment") as caught:
        platform.client(environments=value)
    assert caught.value.code is ErrorCode.INVALID_CONFIGURATION
    assert caught.value.status is None


def test_a_preview_needs_a_name() -> None:
    with pytest.raises(ConfigurationError, match="empty"):
        EnvironmentSelector.preview("")
    with pytest.raises(ConfigurationError):
        EnvironmentSelector.preview(None)  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError):
        EnvironmentSelector("staging")  # type: ignore[arg-type]


def test_selectors_are_immutable_and_comparable() -> None:
    assert EnvironmentSelector.preview("a") == EnvironmentSelector.preview("a")
    assert EnvironmentSelector.preview("a") != EnvironmentSelector.preview("b")
    with pytest.raises(AttributeError):
        EnvironmentSelector.production()._name = "x"  # type: ignore[misc]


def test_the_setting_cannot_widen_a_production_only_key(platform: Platform) -> None:
    staging = platform.preview("staging")
    platform.serve_only(platform.production)
    client = platform.client(
        environments=[EnvironmentSelector.production(), EnvironmentSelector.all_previews()]
    )
    assert client.verify_request(request(platform, None, caller=ORG)).environment.is_production
    assert refusal(platform, client, staging) == ErrorCode.ENVIRONMENT_MISMATCH
    assert deliver(client, platform, staging) == (401, ErrorCode.ENVIRONMENT_MISMATCH)


def test_an_event_for_a_deleted_preview_is_served_only_by_a_client_for_previews(
    platform: Platform,
) -> None:
    deleted = platform.preview("deleted", branch="feature/deleted")
    platform._previews.remove(deleted)
    for environments, expected in (
        (None, (200, None)),
        ([EnvironmentSelector.all_previews()], (200, None)),
        ([EnvironmentSelector.production()], (401, ErrorCode.ENVIRONMENT_MISMATCH)),
        ([EnvironmentSelector.preview("other")], (401, ErrorCode.ENVIRONMENT_MISMATCH)),
    ):
        client = platform.client(environments=environments)
        assert deliver(client, platform, deleted) == expected, environments
