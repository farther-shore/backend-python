from __future__ import annotations

import time
from dataclasses import replace
from typing import Any

import pytest

from conftest import Clock, Platform
from farthershore_backend import (
    ConfigurationError,
    Environment,
    EnvironmentSelector,
    ErrorCode,
    FartherShoreError,
    IncomingRequest,
    WebhookEvent,
    WebhookEventType,
    preview,
    production,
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
    live = client.verify_request(request(platform, None, caller=ORG)).environment
    assert (live.id, live.slug, live.branch) == (None, "production", None)
    assert live.is_production is True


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
    other = platform.sign("POST", "/v1/records/rec_1", caller=ORG)
    headers["x-fs-context"] = other["x-fs-context"]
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


@pytest.mark.parametrize("setting", [production(), "production", "prod"], ids=str)
def test_a_client_for_production_refuses_previews(platform: Platform, setting: Any) -> None:
    staging = platform.preview("staging")
    client = platform.client(environment=setting)
    handled: list[str] = []
    client.on(WebhookEventType.SUBSCRIPTION_CREATED)(
        lambda event: handled.append(event.environment.slug)
    )
    assert client.verify_request(request(platform, None, caller=ORG)).environment.is_production
    assert refusal(platform, client, staging) == ErrorCode.ENVIRONMENT_MISMATCH
    assert deliver(client, platform, None) == (200, None)
    assert deliver(client, platform, staging) == (401, ErrorCode.ENVIRONMENT_MISMATCH)
    assert handled == ["production"]


@pytest.mark.parametrize(
    "setting", [preview("staging"), preview("env_staging"), "staging", "env_staging"], ids=str
)
def test_a_client_for_one_preview_refuses_the_rest(platform: Platform, setting: Any) -> None:
    staging = platform.preview("staging")
    feature = platform.preview("pr-12")
    client = platform.client(environment=setting)
    assert client.verify_request(request(platform, staging, caller=ORG)).environment == staging
    assert refusal(platform, client, None) == ErrorCode.ENVIRONMENT_MISMATCH
    assert refusal(platform, client, feature) == ErrorCode.ENVIRONMENT_MISMATCH
    assert deliver(client, platform, staging) == (200, None)
    assert deliver(client, platform, None) == (401, ErrorCode.ENVIRONMENT_MISMATCH)
    assert deliver(client, platform, feature) == (401, ErrorCode.ENVIRONMENT_MISMATCH)


def test_a_preview_whose_slug_starts_like_production_is_not_production(platform: Platform) -> None:
    impostor = platform.preview("production-copy")
    client = platform.client(environment=production())
    assert refusal(platform, client, impostor) == ErrorCode.ENVIRONMENT_MISMATCH
    client = platform.client(environment="production-copy")
    assert client.verify_request(request(platform, impostor, caller=ORG)).environment == impostor
    assert refusal(platform, client, None) == ErrorCode.ENVIRONMENT_MISMATCH


@pytest.mark.parametrize(
    "value",
    [
        "",
        " staging",
        "staging ",
        " ",
        "*",
        "all",
        "ALL",
        "all-previews",
        "non-production",
        "Production",
        "PROD",
        [],
        ["staging"],
        [production()],
        7,
        True,
        production,
        {"kind": "production"},
    ],
    ids=repr,
)
def test_an_environment_that_is_not_one_environment_is_refused_at_creation(
    platform: Platform, value: Any
) -> None:
    with pytest.raises(ConfigurationError) as caught:
        platform.client(environment=value)
    assert caught.value.code is ErrorCode.INVALID_CONFIGURATION
    assert caught.value.status is None
    assert platform.calls == []


@pytest.mark.parametrize("value", ["", " api", "api ", "*", "all", "All", 7, ["api"]], ids=repr)
def test_a_backend_that_is_not_one_backend_is_refused_at_creation(
    platform: Platform, value: Any
) -> None:
    with pytest.raises(ConfigurationError, match="backend"):
        platform.client(backend=value, environment=production())


def test_a_backend_needs_an_environment(platform: Platform) -> None:
    with pytest.raises(ConfigurationError, match="environment"):
        platform.client(backend="backend")


@pytest.mark.parametrize(
    "name", ["", " a", "*", "all", "all-previews", "non-production", "prod", "Production", None, 7]
)
def test_a_preview_needs_its_own_name(name: Any) -> None:
    with pytest.raises(ConfigurationError):
        preview(name)


def test_selectors_are_immutable_and_comparable() -> None:
    assert preview("a") == preview("a") == EnvironmentSelector("a")
    assert preview("a") != preview("b")
    assert production() == EnvironmentSelector(None)
    assert (production().target, preview("a").target) == ("production", "a")
    with pytest.raises(AttributeError):
        production().name = "x"  # type: ignore[misc]


def test_the_setting_cannot_widen_a_production_only_key(platform: Platform) -> None:
    staging = platform.preview("staging")
    platform.serve_only(platform.production)
    client = platform.client(environment=preview("staging"))
    assert refusal(platform, client, staging) == ErrorCode.ENVIRONMENT_MISMATCH
    assert deliver(client, platform, staging) == (401, ErrorCode.ENVIRONMENT_MISMATCH)


def test_an_event_for_a_deleted_preview_is_served_only_by_a_client_that_may_be_for_it(
    platform: Platform,
) -> None:
    deleted = platform.preview("deleted", branch="feature/deleted")
    platform._previews.remove(deleted)
    for setting, expected in (
        (None, (200, None)),
        (preview("deleted"), (200, None)),
        (production(), (401, ErrorCode.ENVIRONMENT_MISMATCH)),
        (preview("other"), (401, ErrorCode.ENVIRONMENT_MISMATCH)),
    ):
        client = platform.client(environment=setting)
        assert deliver(client, platform, deleted) == expected, setting


def test_the_platform_is_told_the_target_only_when_a_backend_is_named(platform: Platform) -> None:
    platform.preview("staging")
    for options, target in (
        ({}, None),
        ({"environment": "staging"}, None),
        ({"backend": "backend", "environment": production()}, ("backend", "production")),
        ({"backend": "be_test", "environment": "prod"}, ("be_test", "production")),
        ({"backend": "backend", "environment": preview("staging")}, ("backend", "staging")),
    ):
        platform.client(**options).ready()
        sent = platform.bodies["/v1/runtime/bootstrap"][-1].get("target")
        expected = None
        if target is not None:
            expected = {"backend": target[0], "environment": target[1]}
        assert sent == expected, options


def test_an_exact_client_serves_one_backend_in_one_environment(platform: Platform) -> None:
    staging = platform.preview("staging")
    feature = platform.preview("pr-12")
    client = platform.client(backend="backend", environment=preview("staging"))
    assert client.verify_request(request(platform, staging, caller=ORG)).environment == staging
    assert deliver(client, platform, staging) == (200, None)
    for other in (None, feature):
        assert refusal(platform, client, other) == ErrorCode.ENVIRONMENT_MISMATCH
        assert deliver(client, platform, other) == (401, ErrorCode.ENVIRONMENT_MISMATCH)
    foreign = request(platform, staging, caller=ORG, backend_id="be_other")
    with pytest.raises(FartherShoreError) as caught:
        client.verify_request(foreign)
    assert caught.value.code is ErrorCode.ROUTE_MISMATCH
    # None of those could be answered by reading the configuration again.
    assert platform.count("/v1/runtime/bootstrap") == 1


def test_an_exact_client_serves_one_version_of_its_environment(platform: Platform) -> None:
    client = platform.client(backend="backend", environment=production())
    context = client.verify_request(request(platform, None, caller=ORG))
    assert context.environment_epoch == 1
    with pytest.raises(FartherShoreError) as caught:
        client.verify_request(request(platform, None, caller=ORG, environment_epoch=2))
    assert caught.value.code is ErrorCode.ENVIRONMENT_MISMATCH
    assert platform.count("/v1/runtime/bootstrap") == 1


def test_a_client_that_is_not_exact_learns_the_version_from_the_request(
    platform: Platform,
) -> None:
    client = platform.client()
    context = client.verify_request(request(platform, None, caller=ORG, environment_epoch=9))
    assert context.environment_epoch == 9


def test_a_target_the_platform_does_not_have_fails_at_startup(platform: Platform) -> None:
    for options in (
        {"backend": "nope", "environment": production()},
        {"backend": "backend", "environment": "never-created"},
    ):
        with pytest.raises(FartherShoreError):
            platform.client(**options).ready()


CHANGED = [
    {"business": {"id": "biz_other"}},
    {"backend": {"id": "be_other"}, "backendIds": ["be_other"]},
    {"environment": {"id": "env_other"}},
    {"environment": {"id": "env_staging", "epoch": 2}},
    {"environment": {"id": "env_staging", "epoch": ...}},
]


@pytest.mark.parametrize("change", CHANGED, ids=str)
def test_a_refresh_can_never_change_what_a_process_is(
    platform: Platform, clock: Clock, change: dict[str, Any]
) -> None:
    staging = platform.preview("staging")
    platform.overrides["refreshAfterSeconds"] = 60
    client = platform.client(backend="backend", environment="staging", _now=clock)

    def verify() -> Any:
        return client.verify_request(request(platform, staging, caller=ORG, at=clock.now))

    first = verify()
    platform.overrides_exact = change
    clock.advance(61)
    with pytest.raises(FartherShoreError) as caught:
        verify()
    assert (caught.value.code, caught.value.status) == (ErrorCode.ENVIRONMENT_MISMATCH, 401)
    # The configuration it had is kept, so it recovers with the platform.
    assert client._bootstrap._cached is not None
    assert client._bootstrap._cached.identity.business_id == "biz_test"
    platform.overrides_exact = {}
    clock.advance(6)
    assert verify().backend_id == first.backend_id


def test_a_refresh_made_for_a_request_cannot_change_what_a_process_is(
    platform: Platform, clock: Clock
) -> None:
    client = platform.client(_now=clock)
    client.verify_request(request(platform, None, caller=ORG, at=clock.now))
    platform.overrides.update({"business": {"id": "biz_other"}, "routes": [{"id": "route_new"}]})
    with pytest.raises(FartherShoreError) as caught:
        client.verify_request(
            request(platform, None, caller=ORG, at=clock.now, route_id="route_new")
        )
    assert caught.value.code is ErrorCode.ENVIRONMENT_MISMATCH
    # Nor is any other request served until the platform answers for this one again.
    assert client._bootstrap._cached is not None
    assert client._bootstrap._cached.identity.business_id == "biz_test"
    with pytest.raises(FartherShoreError) as caught:
        client.verify_request(request(platform, None, caller=ORG, at=clock.now))
    assert caught.value.code is ErrorCode.ENVIRONMENT_MISMATCH
    platform.overrides["business"] = {"id": "biz_test"}
    clock.advance(6)
    client.verify_request(request(platform, None, caller=ORG, at=clock.now, route_id="route_new"))


@pytest.mark.parametrize("backend", [None, "backend"])
@pytest.mark.parametrize("name", ["pr-42", "7f3k9x-pr-42-acme", "env_7f3k9x-pr-42-acme"])
def test_a_preview_is_selected_by_its_name_slug_or_id(
    platform: Platform, backend: str | None, name: str
) -> None:
    # A real slug is random, so it is never the name a builder knows.
    label = platform.preview("7f3k9x-pr-42-acme", name="pr-42", branch="feature/search")
    other = platform.preview("2b8d1c-pr-43-acme", name="pr-43")
    if backend is not None:
        backend = platform.backend_slug
    client = platform.client(backend=backend, environment=preview(name))
    client.ready()
    assert client.verify_request(request(platform, label, caller=ORG)).environment == label
    assert deliver(client, platform, label)[0] == 200
    for refused in (None, other):
        assert refusal(platform, client, refused) == ErrorCode.ENVIRONMENT_MISMATCH


def test_an_exact_client_trusts_the_environment_the_platform_resolved(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The platform also knows a preview by its pull request, which no label carries."""
    label = platform.preview("7f3k9x-search-acme", name="search")
    monkeypatch.setattr(platform, "_labelled", lambda name: label)
    client = platform.client(backend=platform.backend_slug, environment=preview("pr-42"))
    assert client.verify_request(request(platform, label, caller=ORG)).environment == label
    assert deliver(client, platform, label)[0] == 200
    assert refusal(platform, client, None) == ErrorCode.ENVIRONMENT_MISMATCH


def test_a_name_that_fits_two_previews_selects_neither(platform: Platform) -> None:
    named = platform.preview("7f3k9x-pr-1-acme", name="staging")
    client = platform.client(environment=preview("staging"))
    assert client.verify_request(request(platform, named, caller=ORG)).environment == named
    # A preview made later makes the name ambiguous, for this client too.
    slugged = platform.preview("staging", name="other")
    assert refusal(platform, client, slugged) == ErrorCode.ENVIRONMENT_MISMATCH
    for label in (named, slugged):
        fresh = platform.client(environment=preview("staging"))
        assert refusal(platform, fresh, label) == ErrorCode.ENVIRONMENT_MISMATCH
        assert deliver(fresh, platform, label) == (401, ErrorCode.ENVIRONMENT_MISMATCH)
    exact = platform.client(environment=preview("7f3k9x-pr-1-acme"))
    assert exact.verify_request(request(platform, named, caller=ORG)).environment == named


def test_an_exact_client_leaves_an_ambiguous_name_to_the_platform(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    named = platform.preview("7f3k9x-pr-1-acme", name="staging")
    platform.preview("staging", name="other")
    monkeypatch.setattr(platform, "_labelled", lambda name: named)
    client = platform.client(backend=platform.backend_slug, environment=preview("staging"))
    assert client.verify_request(request(platform, named, caller=ORG)).environment == named
