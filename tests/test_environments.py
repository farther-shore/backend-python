from __future__ import annotations

import time
from dataclasses import replace
from typing import Any

import pytest

from conftest import Platform
from farthershore_backend import (
    Environment,
    Environments,
    EnvironmentSelector,
    EventType,
    FartherShoreError,
    Request,
    WebhookEvent,
)
from farthershore_backend.testing import member

ORG = member("org_1", "mem_1")


def request(platform: Platform, environment: Environment | None, **sign: Any) -> Request:
    headers = platform.sign("POST", "/v1/records/rec_1", environment=environment, **sign)
    return Request(method="POST", path="/v1/records/rec_1", headers=headers)


def refusal(platform: Platform, client: Any, environment: Environment | None) -> str:
    with pytest.raises(FartherShoreError) as caught:
        client.verify_request(request(platform, environment, caller=ORG))
    return caught.value.code


def deliver(client: Any, platform: Platform, environment: Environment | None) -> tuple[int, Any]:
    delivery = platform.sign_webhook(
        "subscription.created",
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

    @client.on(EventType.SUBSCRIPTION_CREATED)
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
    assert refusal(platform, client, staging) == "environment_mismatch"
    assert deliver(client, platform, None) == (200, None)
    assert deliver(client, platform, staging) == (401, "environment_mismatch")


def test_a_key_for_one_preview_refuses_production_and_other_previews(platform: Platform) -> None:
    staging = platform.preview("staging")
    feature = platform.preview("pr-12")
    platform.serve_only(staging)
    client = platform.client()
    assert client.verify_request(request(platform, staging, caller=ORG)).environment == staging
    assert refusal(platform, client, None) == "environment_mismatch"
    assert refusal(platform, client, feature) == "environment_mismatch"
    assert deliver(client, platform, staging) == (200, None)
    assert deliver(client, platform, None) == (401, "environment_mismatch")
    assert deliver(client, platform, feature) == (401, "environment_mismatch")


def test_an_environment_the_business_does_not_have_is_refused(platform: Platform) -> None:
    client = platform.client()
    ghost = Environment(id="env_ghost", slug="ghost", name="ghost", kind="preview")
    assert refusal(platform, client, ghost) == "environment_unknown"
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
        assert error in ("environment_mismatch", "invalid_envelope"), label


def test_a_caller_signed_for_another_environment_is_refused(platform: Platform) -> None:
    staging = platform.preview("staging")
    client = platform.client()
    headers = platform.sign("POST", "/v1/records/rec_1", caller=ORG, environment=staging)
    production = platform.sign("POST", "/v1/records/rec_1", caller=ORG)
    headers["x-fs-context"] = production["x-fs-context"]
    with pytest.raises(FartherShoreError):
        client.verify_request(Request(method="POST", path="/v1/records/rec_1", headers=headers))


def test_a_client_serves_every_environment_of_its_key_by_default(platform: Platform) -> None:
    staging = platform.preview("staging")
    client = platform.client()
    for environment in (None, staging):
        assert client.verify_request(request(platform, environment, caller=ORG)).environment
        assert deliver(client, platform, environment) == (200, None)


def test_a_client_for_production_refuses_previews(platform: Platform) -> None:
    staging = platform.preview("staging")
    client = platform.client(environments=[Environments.production()])
    handled: list[str] = []
    client.on(EventType.SUBSCRIPTION_CREATED)(lambda event: handled.append(event.environment.slug))
    assert client.verify_request(request(platform, None, caller=ORG)).environment.is_production
    assert refusal(platform, client, staging) == "environment_mismatch"
    assert deliver(client, platform, None) == (200, None)
    assert deliver(client, platform, staging) == (401, "environment_mismatch")
    assert handled == ["production"]


@pytest.mark.parametrize("name", ["staging", "env_staging"])
def test_a_client_for_one_preview_refuses_the_rest(platform: Platform, name: str) -> None:
    staging = platform.preview("staging")
    feature = platform.preview("pr-12")
    client = platform.client(environments=[Environments.preview(name)])
    assert client.verify_request(request(platform, staging, caller=ORG)).environment == staging
    assert refusal(platform, client, None) == "environment_mismatch"
    assert refusal(platform, client, feature) == "environment_mismatch"
    assert deliver(client, platform, staging) == (200, None)
    assert deliver(client, platform, None) == (401, "environment_mismatch")
    assert deliver(client, platform, feature) == (401, "environment_mismatch")


def test_a_preview_named_production_never_matches_production(platform: Platform) -> None:
    impostor = platform.preview("production-copy")
    client = platform.client(environments=[Environments.preview("production")])
    assert refusal(platform, client, None) == "environment_mismatch"
    assert refusal(platform, client, impostor) == "environment_mismatch"
    assert deliver(client, platform, None) == (401, "environment_mismatch")


def test_a_client_for_all_previews_refuses_production(platform: Platform) -> None:
    staging = platform.preview("staging")
    feature = platform.preview("pr-12")
    client = platform.client(environments=[Environments.all_previews()])
    for environment in (staging, feature):
        assert client.verify_request(request(platform, environment, caller=ORG)).environment
        assert deliver(client, platform, environment) == (200, None)
    assert refusal(platform, client, None) == "environment_mismatch"
    assert deliver(client, platform, None) == (401, "environment_mismatch")


def test_production_and_one_preview_together(platform: Platform) -> None:
    staging = platform.preview("staging")
    feature = platform.preview("pr-12")
    client = platform.client(
        environments=[
            Environments.production(),
            Environments.preview("pr-12"),
            Environments.preview("not-created-yet"),
        ]
    )
    assert client.verify_request(request(platform, None, caller=ORG)).environment.is_production
    assert client.verify_request(request(platform, feature, caller=ORG)).environment == feature
    assert refusal(platform, client, staging) == "environment_mismatch"
    assert client.is_ready is True


@pytest.mark.parametrize(
    ("value", "error"),
    [
        ([], ValueError),
        ("production", TypeError),
        (["production"], TypeError),
        ([Environments.production(), "staging"], TypeError),
        (Environments.production(), TypeError),
    ],
)
def test_a_malformed_environment_list_is_refused_at_creation(
    platform: Platform, value: Any, error: type[Exception]
) -> None:
    with pytest.raises(error, match="environment"):
        platform.client(environments=value)


def test_a_preview_needs_a_name() -> None:
    with pytest.raises(ValueError, match="empty"):
        Environments.preview("")
    with pytest.raises(TypeError):
        Environments.preview(None)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        EnvironmentSelector("production")  # type: ignore[arg-type]


def test_selectors_are_immutable_and_comparable() -> None:
    assert Environments.preview("a") == Environments.preview("a")
    assert Environments.preview("a") != Environments.preview("b")
    with pytest.raises(AttributeError):
        Environments.production()._name = "x"  # type: ignore[misc]


def test_the_setting_cannot_widen_a_production_only_key(platform: Platform) -> None:
    staging = platform.preview("staging")
    platform.serve_only(platform.production)
    client = platform.client(environments=[Environments.production(), Environments.all_previews()])
    assert client.verify_request(request(platform, None, caller=ORG)).environment.is_production
    assert refusal(platform, client, staging) == "environment_mismatch"
    assert deliver(client, platform, staging) == (401, "environment_mismatch")


def test_an_event_for_a_deleted_preview_is_served_only_by_a_client_for_previews(
    platform: Platform,
) -> None:
    deleted = platform.preview("deleted", branch="feature/deleted")
    platform._previews.remove(deleted)
    for environments, expected in (
        (None, (200, None)),
        ([Environments.all_previews()], (200, None)),
        ([Environments.production()], (401, "environment_mismatch")),
        ([Environments.preview("other")], (401, "environment_mismatch")),
    ):
        client = platform.client(environments=environments)
        assert deliver(client, platform, deleted) == expected, environments
