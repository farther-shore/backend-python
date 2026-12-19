# Farther Shore Backend SDK for Python

> [!WARNING]
> **Currently broken — not suitable for production use yet.** This SDK has not yet been updated for Farther Shore's platform signatures v2 cutover and will reject live gateway requests and webhooks. Use [`@farthershore/backend`](https://www.npmjs.com/package/@farthershore/backend) (`0.32.0+`) for production backends until v2 support lands here.

[![PyPI version](https://img.shields.io/pypi/v/farthershore-backend.svg)](https://pypi.org/project/farthershore-backend/)
[![Python versions](https://img.shields.io/pypi/pyversions/farthershore-backend.svg)](https://pypi.org/project/farthershore-backend/)

The official Python SDK for backends that run behind [Farther Shore](https://farthershore.com).

Farther Shore's gateway authenticates your customers, enforces their plans and
forwards each request to your backend with a signature. On the receiving end,
this SDK:

- **verifies** that every request came through the gateway and was not changed
  or replayed;
- **identifies** the caller: which customer organization, and which member or
  service account;
- **reports usage**, so the request is metered and billed;
- **receives platform webhooks**, such as a new subscription or a failed payment.

It works with any [ASGI](#asgi-and-starlette) or [WSGI](#wsgi) app and has
integrations for [FastAPI](#fastapi), [Flask](#flask) and [Django](#django).
It is fully typed, and its only dependency is
[`cryptography`](https://cryptography.io).

> This is the **backend** SDK: it runs inside your API, on your customers'
> requests. It is not a client for the Farther Shore management API.

## Contents

- [Requirements](#requirements)
- [Installation](#installation)
- [Quick start](#quick-start)
- [The verified request](#the-verified-request)
- [Reporting usage](#reporting-usage)
- [Webhooks](#webhooks)
- [Frameworks](#frameworks)
- [Configuration](#configuration)
- [Errors](#errors)
- [Testing](#testing)
- [Concurrency and deployment](#concurrency-and-deployment)
- [Versioning and support](#versioning-and-support)
- [Contributing, security and license](#contributing-security-and-license)

## Requirements

- Python 3.10 or later (CPython; the free-threaded 3.14 build is tested).
- A Farther Shore business with a backend, and that backend's secret key
  (`fsrt_live_...` or `fsrt_test_...`).

## Installation

```sh
pip install farthershore-backend
```

The framework integrations need only the framework itself. An extra pins a
version this SDK is tested with:

```sh
pip install "farthershore-backend[fastapi]"   # or [starlette], [flask], [django]
```

## Quick start

Put your backend's secret key in the environment. It is the only value the SDK
reads from there:

```sh
export FS_SECRET_KEY=fsrt_live_...
```

Add the middleware, and ask for the caller in your routes. With FastAPI:

```python
from fastapi import FastAPI
from farthershore_backend import Client, Usage
from farthershore_backend.fastapi import Caller, FartherShoreMiddleware

fs = Client()  # reads FS_SECRET_KEY

app = FastAPI()
app.add_middleware(FartherShoreMiddleware, client=fs)


@app.post("/v1/widgets")
def create_widget(caller: Caller, widget: dict):
    caller.report(Usage(meter="widgets", values={"created": 1}))
    return {"org": caller.principal.org_id, "name": widget.get("name")}
```

That is the whole integration. A request that did not come through the
gateway never reaches `create_widget`: the middleware answers it with `401`
and `{"error": "missing_signature"}`. Verification cannot be turned off.

Not using FastAPI? See [Frameworks](#frameworks).

## The verified request

The middleware attaches a `Context` to every request it lets through. Each
framework integration reads it its own way; all of them return the same object.

| Attribute        | What it holds                                                                     |
| ---------------- | --------------------------------------------------------------------------------- |
| `principal`      | The caller: `org_id` plus a member or a service account. `None` if there is none. |
| `permissions`    | The caller's permissions.                                                         |
| `environment`    | Which of your business's environments the request was made in.                    |
| `request_id`     | The request's id across the platform, for logs and support.                       |
| `signed_context` | The subscription, plan and subscriber the request is served under.                |

A signed request can arrive with no caller. `require_principal` refuses those,
and returns a `CallerContext`, whose `principal` and `signed_context` are never
`None`:

```python
from farthershore_backend import require_principal

caller = require_principal(ctx)  # raises: 401 principal_required
caller = require_principal(ctx, permission="reports:export")  # or 403 permission_denied
```

It raises a `FartherShoreError`, which the middleware answers with its status
and `{"error": "<code>"}`.

Narrow the caller when a route is only for people, or only for machines:

```python
from farthershore_backend import require_member, require_service

member = require_member(ctx)  # member.member_id
account = require_service(ctx)  # account.service_account_id
```

The gateway has already enforced the permission each route declares. For finer
checks inside a handler:

```python
from farthershore_backend import has_permission, require_permission

require_permission(ctx, "reports:export")  # raises: 403 permission_denied
if has_permission(ctx, "reports:delete"):
    ...  # show the delete button
```

A request with no permission set holds no permission. The SDK never treats a
missing set as "allow everything".

### Open routes

The middleware verifies every request it sees, so a route that must answer
without the gateway, such as a health check, lives outside it. Mount the
protected API under an app that owns the open routes:

```python
from fastapi import FastAPI
from farthershore_backend import Client
from farthershore_backend.fastapi import FartherShoreMiddleware

fs = Client()
api = FastAPI()
api.add_middleware(FartherShoreMiddleware, client=fs)

app = FastAPI()


@app.get("/healthz")
def healthz():
    return {"ok": True}


app.mount("/", api)
```

In Flask, put the open routes in a second app and combine the two with
Werkzeug's `DispatcherMiddleware`. In Django, answer them in a middleware
listed before `FartherShoreMiddleware`.

## Reporting usage

Report what the request used, never what it cost. The platform prices it.

```python
from farthershore_backend import Usage

ctx.report(Usage(meter="model_usage", values={"input_tokens": 1200, "output_tokens": 350}))
```

`Usage` takes keyword arguments only, and checks them when it is created:

- `meter` is the meter's key as declared in your business.
- `values` are the measures you observed, as non-negative integers.
- `dims` select a catalog entry, such as `{"model": "fast"}`, when the meter is
  priced by one.
- `units_consumed` reports consumption of your business's usage unit directly,
  as exact decimal strings, for routes whose cost the backend decides.

A malformed `Usage` raises `UsageError` (a `ValueError`) where you build it.
Pass every measurement for a request in one call:

```python
ctx.report(
    Usage(meter="model_usage", values={"input_tokens": 1200}, dims={"model": "fast"}),
    Usage(meter="searches", values={"searches": 2}),
)
```

A units-only report names no meter:

```python
ctx.report(Usage(units_consumed={"credits": "7.5"}))
```

### In the response

While the response has not started, usage rides it as signed headers and no
network call is made. The gateway reads those headers and removes them before
your customer sees the response.

### After the response

Usage reported after the response has started cannot ride its headers, so it
is delivered with one signed call to the platform. The same goes for work that
finishes after the handler returns: keep the context and report from there.

```python
import threading


def transcode_later(ctx, job):
    seconds = job.run()
    ctx.report(Usage(meter="transcoding", values={"seconds": seconds}))


threading.Thread(target=transcode_later, args=(ctx, job)).start()
```

A request reports on one lane: on its response headers or after the response,
never both. For the second lane the route must declare post-stream billing in
your business; when it does not, the SDK logs a warning and `meter.warning`
says so. `report` raises `ReportError` when well-formed usage could not be
recorded.

### Streaming

When the output is produced over time, add to the request's meter as you go:

```python
from fastapi.responses import StreamingResponse


@app.post("/v1/complete")
async def complete(caller: Caller):
    meter = caller.meter_stream()

    async def tokens():
        async for token in model.generate():
            meter.add(Usage(meter="model_usage", values={"output_tokens": 1}))
            yield token

    return StreamingResponse(tokens(), media_type="text/event-stream")
```

When the response ends, the middleware reports the total once. A customer who
disconnects halfway is billed for what they received. Delivery runs in the
background and never holds the response open. Call `meter.abort()` to report
nothing.

Under WSGI a server learns that a client went away only when a write fails, so
a stream that stops writing is settled when the server next writes or closes
the response.

### Background usage: no request

> **Not available yet.** This SDK does not yet read the report address from a
> verified request, so its reports cannot reach the platform. Background usage
> reporting works only in the Node SDK for now.

Some usage has no request behind it: a running sandbox, stored data, a nightly
job. Declare it in your business with `fs.backgroundUsage()`, save the
customer's `subscriber_id` and the report address when they start the work, and
report while it runs:

```python
from datetime import datetime, timezone

from farthershore_backend import Client, Usage

fs = Client()


def report_minute(sandbox):
    minute = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    result = fs.report_background_usage(
        Usage(units_consumed={"compute_ms": "60000"}),
        source="sandbox_compute",
        subscriber_id=sandbox.subscriber_id,
        report_url=sandbox.report_url,
        event_id=f"{sandbox.id}:{minute.isoformat()}",
        occurred_at=minute,
    )
    if result.stop:
        sandbox.stop()
```

`report_url` is the report address of one of the customer's requests. The amount
is the same `Usage` a request reports. It is drawn from the same balance and
counted against the same limits as the customer's requests. The work has already
happened, so a report is counted even when nothing is left, and `stop` tells you
to end the work. `stop_reason` is a `BackgroundUsageStopReason`. The work can
only stop when a report is answered, so report often.

`ReportError` means the usage is not confirmed. When its `platform_status` is
`None`, 429 or 5xx, report it again with the same `event_id`, within 7 days of
`occurred_at`: the same `event_id` never counts twice. Any other status is a
refusal: keep the report and fix its cause first.
In async code, await `report_background_usage_async`.

## Webhooks

Farther Shore tells your backend about events such as a new subscription or a
failed payment by calling `POST /_fs/webhooks`. The middleware answers that
path itself: it checks each delivery's signature, then calls the handler you
registered for its type.

```python
from farthershore_backend import Client, WebhookEventType
from farthershore_backend.webhooks import PaymentData, WebhookEvent

fs = Client()


@fs.on(WebhookEventType.SUBSCRIPTION_CREATED)
def provision(event):
    create_workspace(event.data["subscriptionId"], dedupe_key=event.id)


@fs.on(WebhookEventType.PAYMENT_FAILED)
async def flag(event: WebhookEvent[PaymentData]) -> None:
    await accounts.flag(event.data["subscriptionId"])
```

Event types are `WebhookEventType` members, never strings, so a misspelt type
fails when the handler is registered. `event.type` is a `WebhookEventType`, and
`event.data` is typed for every event this SDK version knows; the types are in
`farthershore_backend.webhooks`.

- If a handler raises, the delivery is answered with `500` and the platform
  retries it.
- Event types newer than this SDK are acknowledged, so a platform release never
  causes failed deliveries; there `event.type` is a plain string. Observe them
  with `@fs.on_unknown`.
- The signing secrets are read from the platform with your secret key and
  rotated automatically.

### Handling a delivery once

Deliveries arrive at least once, and `event.id` is the same on every retry of
one event. By default a repeat runs your handler again. Either make the handler
safe to repeat (store `event.id` with what it writes, and skip an id you have
already applied), or give the client a `WebhookStore` and repeats are
acknowledged without running it:

```python
import uuid

from farthershore_backend import Client, WebhookClaim, WebhookClaimState

_DONE = b"done"


class RedisWebhooks:
    """Leases a delivery for five minutes; remembers a handled one for a week."""

    def __init__(self, redis) -> None:
        self.redis = redis

    def claim(self, delivery_id: str) -> WebhookClaim:
        token = uuid.uuid4().hex
        if self.redis.set(f"fs:webhook:{delivery_id}", token, nx=True, ex=300):
            return WebhookClaim(WebhookClaimState.FRESH, token)
        if self.redis.get(f"fs:webhook:{delivery_id}") == _DONE:
            return WebhookClaim(WebhookClaimState.PROCESSED)
        return WebhookClaim(WebhookClaimState.IN_FLIGHT)

    def settle(self, delivery_id: str, token: str, processed: bool) -> None:
        key = f"fs:webhook:{delivery_id}"
        if self.redis.get(key) != token.encode():
            return
        if processed:
            self.redis.set(key, _DONE, ex=7 * 24 * 3600)
        else:
            self.redis.delete(key)


fs = Client(webhook_store=RedisWebhooks(redis_client))
```

Both methods may be coroutines. A store that raises answers the delivery with
`503`, so the platform sends it again.

### Receiving webhooks somewhere else

To receive webhooks on an endpoint of your own, check a delivery yourself:

```python
from farthershore_backend import WebhookVerificationError, verify_webhook

try:
    delivery = verify_webhook(raw_body, headers, [signing_secret])
except WebhookVerificationError as error:
    ...  # answer 401; error.reason is a WebhookVerificationReason
```

## Frameworks

Every integration takes the client you created; none creates one for you.
Create one `Client` per process and pass it everywhere.

### FastAPI

```python
from fastapi import Depends, FastAPI
from farthershore_backend import Client
from farthershore_backend.fastapi import Caller, FartherShoreMiddleware, Verified, requires

fs = Client()
app = FastAPI()
app.add_middleware(FartherShoreMiddleware, client=fs)


@app.get("/v1/reports")
def list_reports(caller: Caller): ...  # needs a caller


@app.delete("/v1/reports/{report_id}", dependencies=[Depends(requires("reports:delete"))])
def delete_report(report_id: str): ...  # needs the permission


@app.get("/v1/status")
def status(ctx: Verified): ...  # works with or without a caller
```

`Caller` is a `CallerContext`; `Verified` is a `Context`. `requires(permission)`
is a dependency that resolves to the `CallerContext`, so it also works as a
parameter: `caller: Annotated[CallerContext, Depends(requires("reports:delete"))]`.
Request bodies, validation and `422` responses work as they do without the SDK.

### ASGI and Starlette

`FartherShoreMiddleware` is a plain ASGI middleware. It works with Starlette,
Litestar, Quart and any other ASGI framework.

```python
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import JSONResponse
from starlette.routing import Route

from farthershore_backend import Client, require_principal
from farthershore_backend.asgi import FartherShoreMiddleware, get_context

fs = Client()


async def me(request):
    caller = require_principal(get_context(request))
    return JSONResponse({"org": caller.principal.org_id})


app = Starlette(
    routes=[Route("/v1/me", me)],
    middleware=[Middleware(FartherShoreMiddleware, client=fs)],
)
```

`get_context` takes a request or a raw ASGI scope. A WebSocket handshake is
verified the same way as a request.

### Flask

```python
from flask import Flask, jsonify
from farthershore_backend import Client, Usage, require_principal
from farthershore_backend.flask import FartherShore, get_context

fs = Client()
app = Flask(__name__)
FartherShore(app, client=fs)


@app.post("/v1/widgets")
def create_widget():
    caller = require_principal(get_context(), permission="widgets:write")
    caller.report(Usage(meter="widgets", values={"created": 1}))
    return jsonify(org=caller.principal.org_id)
```

With an application factory, create `FartherShore(client=fs)` once and call
`init_app(app)`. Flask's request parsing works as usual.

### Django

Set the client in your settings, and list the middleware first:

```python
from farthershore_backend import Client

FARTHERSHORE_CLIENT = Client()

MIDDLEWARE = [
    "farthershore_backend.django.FartherShoreMiddleware",
    # ...
]
```

Then read the caller in a view:

```python
from django.http import JsonResponse
from farthershore_backend import Usage, require_principal
from farthershore_backend.django import get_context


def create_widget(request):
    caller = require_principal(get_context(request), permission="widgets:write")
    caller.report(Usage(meter="widgets", values={"created": 1}))
    return JsonResponse({"org": caller.principal.org_id})
```

The middleware works under WSGI and ASGI, with sync and async views. Without a
`FARTHERSHORE_CLIENT` setting it raises `ConfigurationError` at startup.

- Requests from the gateway carry no CSRF token. Mark API views
  `@csrf_exempt`, or leave `CsrfViewMiddleware` out of an API-only project.
- Django refuses bodies larger than `DATA_UPLOAD_MAX_MEMORY_SIZE` (2.5 MB by
  default). Raise it if your API accepts larger JSON bodies; the platform's
  ceiling is 10 MiB.

### WSGI

`farthershore_backend.wsgi.FartherShoreMiddleware` wraps any WSGI app, such as
Pyramid, Bottle or Falcon.

```python
from farthershore_backend import Client, require_principal
from farthershore_backend.wsgi import FartherShoreMiddleware, get_context

fs = Client()


def application(environ, start_response):
    caller = require_principal(get_context(environ))
    start_response("200 OK", [("Content-Type", "text/plain")])
    return [caller.principal.org_id.encode()]


application = FartherShoreMiddleware(application, client=fs)
```

The gateway signs the request path exactly as it sent it. gunicorn, uWSGI,
waitress and Werkzeug hand that path to the SDK. A server that provides only
the decoded path (the standard library's `wsgiref`) cannot verify a path that
contains an encoded slash (`%2F`).

### Other frameworks

Everything the integrations do is available directly. Build an
`IncomingRequest` with the method, the path and query exactly as sent, the
lower-cased headers and the raw body, and call `verify_request` (or
`verify_request_async`):

```python
from farthershore_backend import Client, FartherShoreError, IncomingRequest

fs = Client()

try:
    ctx = fs.verify_request(
        IncomingRequest(
            method="POST",
            path="/v1/widgets",
            raw_query="page=2",
            headers={name.lower(): value for name, value in headers.items()},
            body=raw_body,
        )
    )
except FartherShoreError as error:
    status, body = error.to_response()  # for example 401 and {"error": ...}
```

## Configuration

Every option is a keyword argument in code. **Only the secret key comes from
the environment**, and only when you do not pass `secret_key`.

| Argument          | Type                            | Default                        | Purpose                                                   |
| ----------------- | ------------------------------- | ------------------------------ | --------------------------------------------------------- |
| `secret_key`      | `str`                           | the `FS_SECRET_KEY` variable   | Your backend's secret key.                                |
| `api_url`         | `str`                           | `DEFAULT_API_URL`              | The Farther Shore API. Change it only for non-production. |
| `environments`    | `Iterable[EnvironmentSelector]` | every one the key serves       | The environments this client serves.                      |
| `nonce_store`     | `NonceStore`                    | in memory, this process        | Where accepted request ids are remembered.                |
| `webhook_secrets` | `Sequence[str]`                 | read from the platform         | Signing secrets for platform webhooks.                    |
| `webhook_store`   | `WebhookStore`                  | none                           | Where handled webhook deliveries are remembered.          |
| `instance_id`     | `str`                           | none                           | Names this process, such as a pod name, in its health.    |
| `logger`          | `logging.Logger`                | the `farthershore_backend` one | Where warnings go.                                        |
| `http_client`     | `HTTPClient`                    | the standard library, pooled   | The function the SDK calls the Farther Shore API with.    |

An option the client cannot honour raises `ConfigurationError` when the client
is created. A missing or malformed secret key raises `FartherShoreError` with
`missing_token` or `invalid_token`.

The SDK logs through the standard `logging` module. It never prints and never
configures logging. The default HTTP client does not read proxy settings from
the environment; to route the SDK's calls through a proxy or a client you
already use, pass `http_client`: a function from `HTTPRequest` to
`HTTPResponse`.

### Environments

By default a client serves every environment its secret key serves: one
deployment handles production and every preview. When each environment has its
own deployment, say which one it is, and a request or webhook for any other is
refused with `environment_mismatch`:

```python
from farthershore_backend import Client, EnvironmentSelector

fs = Client(environments=[EnvironmentSelector.production()])
fs = Client(environments=[EnvironmentSelector.preview("staging")])  # a slug or an id
fs = Client(environments=[EnvironmentSelector.all_previews()])
```

Selectors only narrow what the key serves, never widen it. A preview that does
not exist yet matches nothing until it does. An empty list or a plain string in
place of a selector raises `ConfigurationError`.

Every verified request says which environment it is for, on `ctx.environment`,
and every webhook event on `event.environment`. The label comes from the signed
request, never from a header a caller could set: `id` (`None` for production),
`slug`, `name`, `kind` (an `EnvironmentKind`), `branch` and `is_production`.

### Databases per environment

Choose the database for each request from that label. The SDK keeps no
"current database", and neither should your app: nothing may fall back from a
preview to production, or the other way round. Keep one connection string per
environment slug, open a pool per environment on first use, and close them all
at shutdown:

```python
async def pool_for(environment: Environment) -> AsyncConnectionPool:
    url = database_urls.get(environment.slug)
    if not url:
        raise LookupError(f"no database is configured for {environment.slug}")
    async with pools_lock:
        pool = pools.get(environment.slug)
        if pool is None:
            pool = AsyncConnectionPool(url, max_size=5, open=False)
            await pool.open()
            pools[environment.slug] = pool
    return pool
```

Create the pools inside the running event loop (a FastAPI lifespan), so each
worker process opens its own after it is forked. Webhook handlers choose theirs
with `pool_for(event.environment)`. Keep filtering by organization inside each
database: separate environments do not replace checking who the caller is.

## Errors

Request verification, usage, configuration and webhook errors derive from
`FartherShoreError`:

```text
FartherShoreError                    code, status, message
├── ConfigurationError (ValueError)  a client option cannot be honoured
├── UsageError (ValueError)          usage passed to report is malformed
├── ReportError                      well-formed usage was not recorded
└── WebhookVerificationError         a webhook signature or timestamp failed
```

`code` is an `ErrorCode`, the same in every Farther Shore backend SDK, and
`status` is the HTTP status it is answered with, from `status_for_code`. The
middleware answers an error that has a status with `{"error": "<code>"}`; an
error without one propagates to your code. A `ReportError` carries `reason`
and the platform's answer instead of a code, and a `WebhookVerificationError`
carries a `WebhookVerificationReason`.

Branch on the code with its enum member:

```python
from farthershore_backend import ErrorCode, FartherShoreError, require_permission

try:
    require_permission(ctx, "reports:export")
except FartherShoreError as error:
    if error.code is ErrorCode.PERMISSION_DENIED:
        ...
```

| Code                          | Status | Meaning                                                                      |
| ----------------------------- | ------ | ---------------------------------------------------------------------------- |
| `missing_signature`           | 401    | The request did not come through the gateway.                                |
| `malformed_signature`         | 401    | A required platform header is missing or unreadable.                         |
| `unknown_key_id`              | 401    | The signing key is not one the platform publishes.                           |
| `jwks_unavailable`            | 401    | The configuration or the gateway's keys could not be loaded.                 |
| `bad_signature`               | 401    | The signature does not match the request.                                    |
| `body_hash_mismatch`          | 401    | The body is not the one that was signed, or could not be read.               |
| `route_mismatch`              | 401    | The request was signed for another business or backend.                      |
| `clock_skew`                  | 401    | The request is just outside the replay window. Check the host's clock.       |
| `expired_signature`           | 401    | The request is older than the replay window.                                 |
| `replayed_nonce`              | 401    | This exact request was already accepted once.                                |
| `body_too_large`              | 413    | The body is larger than 10 MiB.                                              |
| `environment_mismatch`        | 401    | The request is for an environment this client does not serve.                |
| `environment_unknown`         | 401    | The signed environment is not one of the business's.                         |
| `missing_token`               | 401    | No secret key was given.                                                     |
| `invalid_token`               | 401    | The secret key is malformed, or the platform rejected it.                    |
| `context_unverified`          | 401    | No verified context, or its caller claims are invalid.                       |
| `principal_required`          | 401    | The route needs a caller and the request has none.                           |
| `member_subject_required`     | 403    | The operation needs a member.                                                |
| `service_subject_required`    | 403    | The operation needs a service account.                                       |
| `surface_not_allowed`         | 403    | The platform refused the request's surface.                                  |
| `route_unknown`               | 403    | Signed correctly, but this backend does not serve the route yet.             |
| `permission_denied`           | 403    | The caller lacks a required permission.                                      |
| `invalid_json`                | 400    | A body that must be JSON is not.                                             |
| `internal_error`              | 500    | An unexpected failure.                                                       |
| `webhook_secrets_unavailable` | 503    | The webhook signing secrets could not be loaded.                             |
| `webhook_secret_missing`      | 503    | No webhook signing secret is available for this key.                         |
| `method_not_allowed`          | 405    | A webhook delivery used a method other than `POST`.                          |
| `payload_too_large`           | 413    | A webhook body is larger than the limit.                                     |
| `raw_body_unavailable`        | 400    | A webhook body could not be read.                                            |
| `invalid_envelope`            | 400    | A webhook body is not a well-formed platform event.                          |
| `business_mismatch`           | 401    | A webhook is for another business.                                           |
| `store_unavailable`           | 503    | Your `WebhookStore` raised; the platform retries.                            |
| `in_flight`                   | 503    | Another delivery of the same webhook is still running; the platform retries. |
| `handler_error`               | 500    | Your webhook handler raised; the platform retries.                           |
| `invalid_meter_key`           | none   | `UsageError`: a meter, measure or dimension key is malformed.                |
| `invalid_meter_value`         | none   | `UsageError`: a usage value is malformed, or a request has too many.         |
| `invalid_units_consumed`      | none   | `UsageError`: a `units_consumed` entry is malformed.                         |
| `invalid_background_usage`    | none   | A background usage field is missing or malformed.                            |
| `invalid_configuration`       | none   | `ConfigurationError`: a client option cannot be honoured.                    |

Every other fixed value is a typed `str` enum too: it compares equal to,
prints as and serializes as its wire string. `SubjectKind`, `MemberVia`,
`CredentialKind`, `EnvironmentKind`, `Transport`, `ReplayMode`,
`WebhookEventType`, `WebhookClaimState`, `WebhookVerificationReason` and
`WebhookOutcome`. Your own data stays a string: meter and measure names,
permissions, preview slugs.

## Testing

`farthershore_backend.testing` stands in for Farther Shore, so your tests need
no network and no real key. It signs requests the way the gateway does and
shows you the usage your handlers reported.

```python
from farthershore_backend.testing import FakePlatform, member


def test_create_widget():
    platform = FakePlatform()
    client = create_app(platform.client()).test_client()

    body = b'{"name": "a"}'
    caller = member("org_1", "mem_1", "widgets:write")
    headers = platform.sign("POST", "/v1/widgets", body=body, caller=caller)
    response = client.post(
        "/v1/widgets", data=body, headers=headers, content_type="application/json"
    )

    assert response.status_code == 200
    assert platform.header_usage(response.headers) == {"widgets": {"created": 1}}
```

- `sign` returns the headers the gateway adds; send them unchanged with any
  test client. Sign as a service account with `service(...)`, or with no
  caller by leaving `caller` out.
- `platform.client(**options)` builds a `Client` wired to the fake platform;
  it takes the same options as `Client`.
- `platform.reports` holds usage delivered after a response started.
- `platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, data)` builds a
  signed webhook delivery.
- `platform.preview("staging")` and `platform.production` sign for an
  environment; `platform.serve_only(...)` narrows the key, to test that other
  environments are refused.
- To test a server running in another process, give both sides
  `FakePlatform(signing_seed=...)` with the same seed.

## Concurrency and deployment

### Sharing one client

One client serves blocking and `async` code, and is safe to share across every
thread and task in a process. Create it once, at startup, and pass it to the
middleware. Creating it makes no network call: it loads its configuration on
the first request, and once loaded, verifying a request makes no network call
(about 60 microseconds). Bodies over 256 KiB are hashed in a worker thread, and
every call to the platform runs off the event loop.

Methods that may call the platform come in two forms; the middleware picks the
right one:

| Blocking              | For `async` code                  |
| --------------------- | --------------------------------- |
| `fs.ready()`          | `await fs.ready_async()`          |
| `fs.close()`          | `await fs.close_async()`          |
| `fs.verify_request()` | `await fs.verify_request_async()` |
| `ctx.report()`        | `await ctx.report_async()`        |
| `meter.end()`         | `await meter.end_async()`         |

`ctx.report()` and `meter.add()` never block while the response has not
started. Use `report_async` and `end_async` once the response is streaming.

A Python process runs Python code on one core at a time, so run several worker
processes (`uvicorn --workers 4`, gunicorn) or several replicas. Each process
loads its own configuration. With a server that forks after loading the app
(gunicorn `--preload`), call `ready()` in each worker, not before the fork.

### Replicas and replay protection

Any replica can serve any request. Two things are kept per process unless you
share them.

**Replay protection.** A signed request is valid for about five minutes. Each
process remembers the request ids it has accepted, in memory, which stops a
replay against the same process. With several processes, a captured request
can be accepted once by each of them. To accept it once in total, share the
store and keep each id for at least **605 seconds** (twice the window, plus the
clock difference the SDK allows):

```python
class RedisNonces:
    def __init__(self, redis) -> None:
        self.redis = redis

    def check_and_remember(self, request_id: str) -> bool:
        stored = self.redis.set(f"fs:nonce:{request_id}", 1, nx=True, ex=605)
        return not stored


fs = Client(nonce_store=RedisNonces(redis_client), instance_id=pod_name)
```

`check_and_remember` returns `True` for an id it has seen. In an ASGI app it
may be a coroutine. If the store raises, the request is refused, never waved
through. `fs.replay_protection.mode` is a `ReplayMode` saying which kind a
process has.

**Webhook de-duplication.** See [Handling a delivery once](#handling-a-delivery-once).

Name each process with `instance_id`, such as the pod name, to tell replicas
apart in the health they report.

### Startup, readiness and shutdown

```python
from contextlib import asynccontextmanager

from fastapi import FastAPI, Response
from farthershore_backend.fastapi import routes


@asynccontextmanager
async def lifespan(app: FastAPI):
    await fs.ready_async(routes(app))
    yield
    await fs.close_async()


@app.get("/readyz")
def readyz(response: Response):
    if not fs.is_ready:
        response.status_code = 503
    return {"ready": fs.is_ready}
```

- `fs.ready()` loads the configuration, so a bad secret key fails fast, and
  tells the platform this process is ready. Given the routes your app serves,
  it also compares them with the routes your business declares and reports a
  difference; that never stops your app from starting. `routes(app)` lists
  them for FastAPI, Starlette and Flask; elsewhere pass `(method, path)` pairs.
- `fs.is_ready` says whether the configuration is loaded, with no network
  call. Serve it from a readiness endpoint, and keep liveness separate.
- `fs.close()` waits for usage still being delivered (30 seconds by default),
  then tells the platform this process is stopping. It returns `False` if
  deliveries were still in flight. Call it after the server has stopped
  accepting requests.
- A client is a context manager: `with Client() as fs:` and
  `async with Client() as fs:` close it on exit.
- `fs.health()` and `fs.replay_protection` describe the client for a log line
  or a smoke test.

## Versioning and support

This package follows [semantic versioning](https://semver.org). While it is
below `1.0.0`, a minor release may include breaking changes; each is listed in
the [changelog](CHANGELOG.md). Fixes go to the newest minor release only. The
package supports Python 3.10 and every newer release; raising the minimum is a
minor release. The error codes and value sets are shared with the TypeScript,
Go and Rust SDKs and change in all four together.

- [Farther Shore documentation](https://docs.farthershore.com)
- [Python API template](https://github.com/farther-shore/api-template-python)

## Contributing, security and license

This repository is published from Farther Shore's main source tree, and each
release replaces its contents. Please open an issue rather than a pull request.
The tests are not part of the installed package; to run them:

```sh
pip install -e . --group dev
pytest
```

Do not report a suspected vulnerability in a public issue: report it privately
through this repository's Security tab.

MIT. See [LICENSE](LICENSE).
