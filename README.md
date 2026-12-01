# Farther Shore Backend SDK for Python

[![PyPI version](https://img.shields.io/pypi/v/farthershore-backend.svg)](https://pypi.org/project/farthershore-backend/)
[![Python versions](https://img.shields.io/pypi/pyversions/farthershore-backend.svg)](https://pypi.org/project/farthershore-backend/)

The official Python SDK for backends that run behind [Farther Shore](https://farthershore.com).

Farther Shore's gateway authenticates your customers, enforces their plans and
forwards each request to your backend with a signature. This SDK does three
things on the receiving end:

- **Verifies** that every request came through the gateway and was not changed
  or replayed.
- **Identifies** the caller: which customer organization, and which member or
  service account.
- **Reports usage**, so the request is metered and billed.

It works with any [ASGI](#asgi-and-starlette) or [WSGI](#wsgi) app, and has
integrations for [FastAPI](#fastapi), [Flask](#flask) and [Django](#django).
It is fully typed, and its only dependency is
[`cryptography`](https://cryptography.io).

> This is the **backend** SDK: it runs inside your API, on your customers'
> requests. It is not a client for the Farther Shore management API.

## Contents

- [Installation](#installation)
- [Quick start](#quick-start)
- [The verified request](#the-verified-request)
- [Reporting usage](#reporting-usage)
- [Streaming responses](#streaming-responses)
- [Frameworks](#frameworks)
- [Open routes](#open-routes)
- [Webhooks](#webhooks)
- [Errors](#errors)
- [Testing](#testing)
- [Configuration](#configuration)
- [Startup, readiness and shutdown](#startup-readiness-and-shutdown)
- [Concurrency](#concurrency)
- [One server or many replicas](#one-server-or-many-replicas)
- [Preview environments and databases](#preview-environments-and-databases)
- [Versioning](#versioning)

## Installation

```sh
pip install farthershore-backend
```

Requires Python 3.10 or later. The framework integrations need only the
framework itself; an extra pins a version this SDK is tested with:

```sh
pip install "farthershore-backend[fastapi]"   # or [starlette], [flask], [django]
```

## Quick start

Set your business's secret key in the environment:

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
def create_widget(fs: Caller, widget: dict):
    # fs.principal is the verified caller.
    fs.report(Usage("widgets", {"created": 1}))
    return {"org": fs.principal.org_id, "name": widget.get("name")}
```

That is the whole integration. A request that did not come through the
gateway never reaches `create_widget`; it is answered with `401` and
`{"error":"missing_signature"}`. There is no option to turn verification off.

Not using FastAPI? See [Frameworks](#frameworks).

## The verified request

The middleware attaches a `Context` to every request it lets through. Each
framework integration has its own way to read it; they all return the same
object.

| Attribute        | What it holds                                                                   |
| ---------------- | ------------------------------------------------------------------------------- |
| `principal`      | The caller: `org_id` plus a member or service account. `None` if there is none. |
| `permissions`    | The caller's permissions.                                                       |
| `environment`    | Which of your business's environments the request was made in.                  |
| `request_id`     | The request's id across the platform, for logs and support.                     |
| `signed_context` | The subscription, plan and subscriber the request is served under.              |

A signed request can arrive with no caller. `require_principal` refuses those:

```python
from farthershore_backend import require_principal

fs = require_principal(fs)  # raises 401 principal_required
fs = require_principal(fs, permission="reports:export")  # or 403 permission_denied
```

It raises a `FartherShoreError`, which the middleware answers for you with the
right status and `{"error":"<code>"}`.

Narrow the caller when a route is only for people, or only for machines:

```python
from farthershore_backend import require_member, require_service

member = require_member(fs)  # member.member_id
account = require_service(fs)  # account.service_account_id
```

The gateway has already enforced the permission each route declares. For finer
checks inside a handler:

```python
from farthershore_backend import has_permission, require_permission

require_permission(fs, "reports:export")  # raises 403 permission_denied
if has_permission(fs, "reports:delete"):
    ...  # show the delete button
```

A request with no permission set holds no permission. The SDK never treats a
missing set as "allow everything".

## Reporting usage

Report what the request used, never what it cost. The platform prices it.

```python
from farthershore_backend import Usage

fs.report(Usage("model_usage", {"input_tokens": 1200, "output_tokens": 350}))
```

- `meter` is the meter's key as declared in your business.
- `values` are the measures you observed, as non-negative integers.
- `dims` select a catalog entry, such as `{"model": "fast"}`, when the meter is
  priced by one.
- `units_consumed` reports consumption of your business's usage unit directly,
  as exact decimal strings such as `{"credits": "7.5"}`, for routes whose cost
  the backend decides.

Pass every measurement for a request in one call:

```python
fs.report(
    Usage("model_usage", {"input_tokens": 1200}, dims={"model": "fast"}),
    Usage("searches", {"searches": 2}, dims={"model": "fast"}),
)
```

While the response has not started, the usage is attached to it as signed
headers and no network call is made. The gateway reads those headers and
removes them before your customer sees the response.

`report` raises `UsageError` when the usage is malformed, and `ReportError`
when it was well formed but could not be recorded.

## Streaming responses

When the output is produced over time, add to the request's meter as you go:

```python
from fastapi.responses import StreamingResponse


@app.post("/v1/complete")
async def complete(fs: Caller):
    meter = fs.meter_stream()

    async def tokens():
        async for token in model.generate():
            meter.add(Usage("model_usage", {"output_tokens": 1}))
            yield token

    return StreamingResponse(tokens(), media_type="text/event-stream")
```

When the response ends, the middleware reports the total once. A customer who
disconnects halfway is billed for what they received, not for nothing and not
for the whole response. Delivery happens in the background and never holds the
response open.

Usage reported after the response has started cannot ride its headers, so it
is delivered with one signed call to the platform. The same goes for work that
finishes after the handler returns: keep the `Context` and report from there.

```python
import threading


def transcode_later(fs, job):
    seconds = job.run()
    fs.report(Usage("transcoding", {"seconds": seconds}))


threading.Thread(target=transcode_later, args=(fs, job)).start()
```

A request reports on one lane: either on its response headers or after the
response, never both. For the second lane the route must declare post-stream
billing in your business; `meter.warning` says so when it does not.

Under WSGI a server learns that a client went away only when a write fails, so
a stream that stops writing is settled when the server next writes or closes
the response.

## Frameworks

### FastAPI

```python
from typing import Annotated

from fastapi import Depends, FastAPI
from farthershore_backend import Client, Context
from farthershore_backend.fastapi import (
    Caller,
    FartherShoreMiddleware,
    Verified,
    require_principal,
)

app = FastAPI()
app.add_middleware(FartherShoreMiddleware, client=Client())


@app.get("/v1/reports")
def list_reports(fs: Caller): ...  # needs a caller


@app.delete("/v1/reports/{report_id}")
def delete_report(
    report_id: str,
    fs: Annotated[Context, Depends(require_principal("reports:delete"))],
): ...  # needs the permission


@app.get("/v1/status")
def status(fs: Verified): ...  # works with or without a caller
```

Request bodies, validation and `422` responses work as they do without the
SDK.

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


async def me(request):
    fs = require_principal(get_context(request))
    return JSONResponse({"org": fs.principal.org_id})


app = Starlette(
    routes=[Route("/v1/me", me)],
    middleware=[Middleware(FartherShoreMiddleware, client=Client())],
)
```

`get_context` takes a request or a raw ASGI scope. In Starlette the context is
also `request.state.farthershore`. A WebSocket handshake is verified the same
way as a request.

### Flask

```python
from flask import Flask, jsonify
from farthershore_backend import Client, Usage
from farthershore_backend.flask import FartherShore, require_principal

app = Flask(__name__)
FartherShore(app, Client())


@app.post("/v1/widgets")
def create_widget():
    fs = require_principal(permission="widgets:write")
    fs.report(Usage("widgets", {"created": 1}))
    return jsonify(org=fs.principal.org_id)
```

With an application factory, create `FartherShore()` once and call
`init_app(app)`. `farthershore_backend.flask.get_context()` returns the
context without requiring a caller. `request.get_json()`, `request.form` and
the rest of Flask's request parsing work as usual.

### Django

List the middleware first:

```python
MIDDLEWARE = [
    "farthershore_backend.django.FartherShoreMiddleware",
    # ...
]
```

Then read the caller in a view:

```python
from django.http import JsonResponse
from farthershore_backend import Usage
from farthershore_backend.django import require_principal


def create_widget(request):
    fs = require_principal(request, permission="widgets:write")
    fs.report(Usage("widgets", {"created": 1}))
    return JsonResponse({"org": fs.principal.org_id})
```

The context is also `request.farthershore`. The middleware works under WSGI
and ASGI, with sync and async views. It uses `Client()` unless you set
`FARTHERSHORE_CLIENT` in your settings.

Two things to know:

- Requests from the gateway carry no CSRF token. Mark API views
  `@csrf_exempt`, or leave `CsrfViewMiddleware` out of an API-only project.
- Django refuses bodies larger than `DATA_UPLOAD_MAX_MEMORY_SIZE` (2.5 MB by
  default) on its own. Raise it if your API accepts larger JSON bodies; the
  platform's ceiling is 10 MiB.

### WSGI

`farthershore_backend.wsgi.FartherShoreMiddleware` wraps any WSGI app, such as
Pyramid, Bottle or Falcon.

```python
from farthershore_backend import Client, require_principal
from farthershore_backend.wsgi import FartherShoreMiddleware, get_context


def application(environ, start_response):
    fs = require_principal(get_context(environ))
    start_response("200 OK", [("Content-Type", "text/plain")])
    return [fs.principal.org_id.encode()]


application = FartherShoreMiddleware(application, Client())
```

The gateway signs the request path exactly as it sent it. gunicorn, uWSGI,
waitress and Werkzeug hand that path to the SDK. A server that provides only
the decoded path (the standard library's `wsgiref`) cannot verify a path that
contains an encoded slash (`%2F`).

### Other frameworks

Everything the integrations do is available directly. Build a `Request` with
the method, the path and query exactly as sent, the headers and the raw body,
and call `Client.verify_request` (or `verify_request_async`):

```python
from farthershore_backend import Client, FartherShoreError, Request

fs = Client()

try:
    context = fs.verify_request(
        Request(
            method="POST",
            path="/v1/widgets",
            raw_query="page=2",
            headers={name.lower(): value for name, value in headers.items()},
            body=raw_body,
        )
    )
except FartherShoreError as error:
    status, body = error.to_response()  # 401, {"error": "bad_signature"}
```

## Open routes

The middleware verifies every request it sees, so a route that must answer
without the gateway, such as a health check, lives outside it. Mount the
protected API under an app that owns the open routes:

```python
from fastapi import FastAPI
from farthershore_backend import Client
from farthershore_backend.fastapi import FartherShoreMiddleware

api = FastAPI()
api.add_middleware(FartherShoreMiddleware, client=Client())

app = FastAPI()


@app.get("/healthz")
def healthz():
    return {"ok": True}


app.mount("/", api)
```

In Flask, put the open routes in a second app and combine the two with
Werkzeug's `DispatcherMiddleware`. In Django, answer them in a middleware
listed before `FartherShoreMiddleware`.

## Webhooks

Farther Shore tells your backend about events such as a new subscription or a
failed payment by calling `POST /_fs/webhooks`. The middleware answers that
path itself: it checks each delivery's signature, then calls the handler you
registered for its type.

```python
from farthershore_backend import Client, EventType
from farthershore_backend.webhooks import PaymentData, WebhookEvent

fs = Client()


@fs.on(EventType.SUBSCRIPTION_CREATED)
def provision(event):
    create_workspace(event.data["subscriptionId"], idempotency_key=event.id)


@fs.on(EventType.PAYMENT_FAILED)
async def flag(event: WebhookEvent[PaymentData]) -> None:
    await accounts.flag(event.data["subscriptionId"])
```

Event types are `EventType` members, never strings, so a misspelt type fails
when the handler is registered. `event.data` is typed for every event this SDK
version knows; the types are in `farthershore_backend.webhooks`.

- If a handler raises, the delivery is answered with `500` and the platform
  retries it.
- Event types this SDK version does not know are acknowledged, so a platform
  release never causes failed deliveries. Observe them with `@fs.on_unknown`.
- The signing secrets are read from the platform with your secret key and
  rotated automatically.

### Handling a delivery once

Deliveries arrive at least once, and `event.id` is the same on every retry of
one event. The SDK remembers nothing between deliveries, so by default a
repeat runs your handler again. Either make the handler safe to repeat (store
`event.id` with what it writes, and skip an id you have already applied), or
give the client a store and repeats are acknowledged without running it:

```python
import uuid

import redis

from farthershore_backend import Client, WebhookClaim, WebhookClaimState


class RedisWebhooks:
    """Leases a delivery for five minutes; remembers a handled one for a week."""

    def __init__(self, client: redis.Redis) -> None:
        self.client = client

    def claim(self, delivery_id: str) -> WebhookClaim:
        token = uuid.uuid4().hex
        if self.client.set(f"fs:webhook:{delivery_id}", token, nx=True, ex=300):
            return WebhookClaim(WebhookClaimState.FRESH, token)
        held = self.client.get(f"fs:webhook:{delivery_id}")
        if held == b"done":
            return WebhookClaim(WebhookClaimState.PROCESSED)
        return WebhookClaim(WebhookClaimState.IN_FLIGHT)

    def settle(self, delivery_id: str, token: str, processed: bool) -> None:
        key = f"fs:webhook:{delivery_id}"
        if self.client.get(key) != token.encode():
            return
        if processed:
            self.client.set(key, "done", ex=7 * 24 * 3600)
        else:
            self.client.delete(key)


fs = Client(webhook_store=RedisWebhooks(redis.Redis()))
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

## Errors

Every refusal is a `FartherShoreError` with a stable `code`, a `Code` member,
and the HTTP `status` to answer with. The middleware writes it as
`{"error":"<code>"}`.

```python
from farthershore_backend import Code, FartherShoreError

try:
    require_permission(fs, "reports:export")
except FartherShoreError as error:
    if error.code is Code.PERMISSION_DENIED:
        ...
```

| Code                                                        | Status | Meaning                                                          |
| ----------------------------------------------------------- | ------ | ---------------------------------------------------------------- |
| `missing_signature`, `malformed_signature`, `bad_signature` | 401    | The request did not come through the gateway, or was changed.    |
| `body_hash_mismatch`                                        | 401    | The body is not the one the gateway signed.                      |
| `expired_signature`, `clock_skew`                           | 401    | The signature is too old. Check the host's clock.                |
| `replayed_nonce`                                            | 401    | This exact request was already accepted once.                    |
| `route_mismatch`, `environment_mismatch`                    | 401    | The request is for another business, backend or environment.     |
| `invalid_token`, `missing_token`                            | 401    | The secret key is missing or was rejected.                       |
| `principal_required`                                        | 401    | The request is verified but has no caller.                       |
| `permission_denied`                                         | 403    | The caller lacks a permission.                                   |
| `member_subject_required`, `service_subject_required`       | 403    | The route is for the other kind of caller.                       |
| `route_unknown`                                             | 403    | Signed correctly, but this backend does not serve the route yet. |
| `body_too_large`                                            | 413    | The body is over 10 MiB.                                         |

Two more exceptions come from reporting usage:

| Exception     | Raised when                                                              |
| ------------- | ------------------------------------------------------------------------ |
| `UsageError`  | The usage is malformed. It is a `ValueError`; `code` says what is wrong. |
| `ReportError` | The usage was well formed but could not be recorded.                     |

### Fixed values

Wherever the SDK takes or returns one of a fixed set of values, it is a typed
value, never a string you have to spell. Each is a `str` enum: it compares
equal to, prints as and serializes as its wire string.

| Type                        | Where                                                 |
| --------------------------- | ----------------------------------------------------- |
| `Code`                      | `FartherShoreError.code`, `UsageError.code`           |
| `EventType`                 | `fs.on(...)`, `event.type`                            |
| `SubjectKind`, `Via`        | `principal.subject.kind`, `principal.subject.via`     |
| `CredentialKind`            | `credential_kind(fs)`                                 |
| `EnvironmentKind`           | `fs.environment.kind`, `event.environment.kind`       |
| `Environments`              | `Client(environments=[...])`                          |
| `Transport`                 | `ReportResult.transport`                              |
| `ReplayMode`                | `fs.replay_protection.mode`                           |
| `WebhookClaimState`         | `WebhookClaim.state`, returned by your `WebhookStore` |
| `WebhookVerificationReason` | `WebhookVerificationError.reason`                     |

Your own data stays a string: meter and measure names, permissions, preview
slugs.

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
    headers = platform.sign(
        "POST", "/v1/widgets", body=body, caller=member("org_1", "mem_1", "widgets:write")
    )
    response = client.post(
        "/v1/widgets", data=body, headers=headers, content_type="application/json"
    )

    assert response.status_code == 200
    assert platform.header_usage(response.headers) == {"widgets": {"created": 1}}
```

`sign` returns the headers the gateway adds; send them unchanged with any test
client. Sign as a service account with `service(...)`, or with no caller by
leaving `caller` out. `platform.reports` holds usage delivered after a
response started, and `platform.sign_webhook(...)` builds a signed webhook
delivery. To test a server running in another process, give both sides
`FakePlatform(signing_seed=...)` with the same seed.

## Configuration

`Client()` needs only the secret key. Everything else is optional, and every
option is an argument in code: the SDK reads no environment variable except
`FS_SECRET_KEY` and `FS_CORE_URL`.

| Argument          | Default                        | Purpose                                                 |
| ----------------- | ------------------------------ | ------------------------------------------------------- |
| `secret_key`      | `FS_SECRET_KEY`                | The business's secret key.                              |
| `api_url`         | `FS_CORE_URL`, then production | The Farther Shore API. Set only for non-production use. |
| `nonce_store`     | in memory                      | Where accepted request ids are remembered.              |
| `webhook_secrets` | read from the platform         | Signing secrets for platform webhooks.                  |
| `webhook_store`   | none                           | Where handled webhook deliveries are remembered.        |
| `environments`    | every one the key serves       | The environments this client serves.                    |
| `instance_id`     | none                           | Names this process, such as a pod name, in its reports. |
| `logger`          | `farthershore_backend`         | Where warnings go.                                      |
| `transport`       | the standard library, pooled   | The function used to call the Farther Shore API.        |

The SDK logs through the standard `logging` module, on the
`farthershore_backend` logger. It never prints and never configures logging.

The default transport does not read proxy settings from the environment. To
route the SDK's calls through a proxy, or through an HTTP client you already
use, pass `transport`: a function from `HTTPRequest` to `HTTPResponse`.

## Startup, readiness and shutdown

Creating a client makes no network call. It loads its configuration on the
first request and refreshes it when it goes stale; once loaded, verifying a
request makes no network call.

```python
from contextlib import asynccontextmanager

from farthershore_backend.fastapi import routes


@asynccontextmanager
async def lifespan(app):
    await fs.ready_async(routes(app))
    yield
    await fs.close_async()
```

- **`fs.ready()`** loads the configuration at startup, so a bad secret key
  fails fast, and tells the platform this process is ready. Pass it the routes
  your app serves and it also compares them with the routes your business
  declares. A difference is reported to the platform, where you see it before
  a customer finds a route that is declared but not served. The comparison
  never stops your app from starting. `routes(app)` lists them for FastAPI,
  Starlette and Flask; for other frameworks pass `(method, path)` pairs.
- **`fs.is_ready`** says whether the configuration is loaded, without a network
  call. Serve it from a readiness endpoint, and keep liveness separate.
- **`fs.close()`** waits for usage still being delivered, then tells the
  platform this process is stopping. Call it after your server has stopped
  accepting requests, such as on `SIGTERM`. It returns `False` if deliveries
  were still in flight when its timeout (30 seconds by default) ran out.
- **`fs.health()`** and **`fs.replay_protection`** describe the client for a
  log line or a smoke test.

```python
from fastapi import Response


@app.get("/readyz")
def readyz(response: Response):
    response.status_code = 200 if fs.is_ready else 503
    return {"ready": fs.is_ready}
```

## Concurrency

One client serves both blocking and `async` code, and is safe to share across
every thread and task in a process.

**Async servers (FastAPI, Starlette, Django under ASGI).** The middleware never
blocks the event loop. Verifying a request is pure computation once the
configuration is loaded: about 60 microseconds, of which the signature check
is about 40. A request body over 256 KiB is hashed in a worker thread (hashing
10 MiB takes 4 ms). Loading configuration and keys, delivering usage after a
response and reading webhook secrets all run in worker threads, and
concurrent requests that need the same load share one call. `async def` and
plain `def` endpoints both work; FastAPI runs the plain ones in its thread
pool and the verified context is the same object in both.

**Threaded servers (Flask, Django under WSGI, gunicorn).** Every cache is
guarded, and the verified context lives on the request, never in a global.

Methods that may call the platform come in two forms, and the middleware picks
the right one for you:

| Blocking              | For `async` code                  |
| --------------------- | --------------------------------- |
| `fs.ready()`          | `await fs.ready_async()`          |
| `fs.close()`          | `await fs.close_async()`          |
| `fs.verify_request()` | `await fs.verify_request_async()` |
| `context.report()`    | `await context.report_async()`    |
| `meter.end()`         | `await meter.end_async()`         |

`context.report()` and `meter.add()` never block while the response has not
started, so they are safe to call from `async` handlers as they are. Use
`report_async` and `end_async` once the response is streaming.

**Using every core.** A Python process runs on one CPU core at a time, so
run several worker processes (`uvicorn --workers 4`, or gunicorn) or several
replicas. Each process loads its own configuration and keys; nothing is shared
and nothing needs a leader.

**Free-threaded Python.** The SDK's own tests pass on the free-threaded build
of CPython 3.14 with the GIL off, and `cryptography` ships wheels for it. The
framework integrations have not been tested there.

**Forking servers.** With a server that loads the app and then forks workers
(gunicorn `--preload`), each worker opens its own connections to Farther
Shore; none are shared with the parent. Call `ready()` in the worker, not
before the fork, so each worker reports its own health.

## One server or many replicas

The SDK holds nothing a process cannot rebuild, so any replica can serve any
request, and replicas can be added or stopped at any time. Two things are kept
per process unless you share them:

**Replay protection.** A signed request is valid for about five minutes, in
every deployment. Inside that window each process remembers the request ids it
has seen, in memory. That stops a replay against the same process. With
several worker processes or replicas, a captured request can be accepted once
by each of them until it expires. To have it accepted once in total, share the
store, and keep each id for at least 605 seconds (twice the window, plus the
clock difference the SDK allows):

```python
import redis


class RedisNonces:
    def __init__(self, client: redis.Redis) -> None:
        self.client = client

    def check_and_remember(self, request_id: str) -> bool:
        stored = self.client.set(f"fs:nonce:{request_id}", 1, nx=True, ex=605)
        return not stored


fs = Client(nonce_store=RedisNonces(redis.Redis()))
```

In an ASGI app, make `check_and_remember` a coroutine (with `redis.asyncio`)
and it is awaited on the event loop. If the store raises, the request is
refused, never waved through. `fs.replay_protection` reports which mode a
process is in.

**Webhook de-duplication.** See [Handling a delivery once](#handling-a-delivery-once).

Name each process with `instance_id`, such as the pod name, to tell replicas
apart in the health status they report.

## Preview environments and databases

One process with one secret key whose scope is `all` serves production and
every preview environment. Every verified request says which environment it
is for, on `fs.environment`, and every webhook event says the same on
`event.environment`. The label comes from the signed request, never from a
header a caller could set, and it is present on open routes too.

| Field           | Production     | A preview                        |
| --------------- | -------------- | -------------------------------- |
| `id`            | `None`         | A stable id                      |
| `slug`          | `"production"` | Its URL-safe name                |
| `name`          | `"production"` | Its display name                 |
| `kind`          | `"production"` | `"preview"`                      |
| `branch`        | `None`         | The branch it follows, or `None` |
| `is_production` | `True`         | `False`                          |

A key scoped to production, or to particular previews, refuses a request or an
event for any other environment with `environment_mismatch`. An environment
the business does not have is refused with `environment_unknown`.

Choose the database for each request from the label. The SDK keeps no
"current database", and neither should your app: nothing may fall back from a
preview to production, or from production to a preview. The SDK does not
create, copy or delete databases or database branches.

### One deployment for everything, or one per environment

By default a client serves every environment its secret key serves. That is
the setup for one deployment that handles production and all previews:

```python
fs = Client()
```

When each environment has its own deployment, tell the client which one it
is, so a request or webhook for any other environment is refused with
`environment_mismatch`:

```python
from farthershore_backend import Client, Environments

# The production deployment.
fs = Client(environments=[Environments.production()])

# A preview's deployment, named by its slug or id.
fs = Client(environments=[Environments.preview("staging")])

# One deployment for every preview, another for production.
fs = Client(environments=[Environments.all_previews()])
```

The setting is code, not configuration: nothing reads it from an environment
variable. Combine selectors to serve several environments. They can only
narrow what the key serves, never widen it.

| Selector                      | Serves                                             |
| ----------------------------- | -------------------------------------------------- |
| `Environments.production()`   | Production only                                    |
| `Environments.preview(name)`  | The preview with that slug or id; never production |
| `Environments.all_previews()` | Every preview, not production                      |

A preview that does not exist yet is allowed and matches nothing until it
does. An empty list, an empty preview name, or a plain string in place of a
selector is an error when the client is created.

### Supabase branches

Create a Supabase branch for each preview and keep each connection string in
your host's secrets, keyed by environment slug, for example in
`DATABASE_URLS_JSON`. Open one pool per environment, the first time it is
needed, and close them all at shutdown. This uses
[psycopg](https://www.psycopg.org/psycopg3/docs/advanced/pool.html) in an
async app:

```python
import asyncio
import json
import os

from farthershore_backend import Environment
from psycopg_pool import AsyncConnectionPool


class Databases:
    """One connection pool per environment, opened on first use."""

    def __init__(self) -> None:
        self._urls: dict[str, str] = json.loads(os.environ.get("DATABASE_URLS_JSON", "{}"))
        self._pools: dict[str, AsyncConnectionPool] = {}
        self._lock = asyncio.Lock()

    async def pool_for(self, environment: Environment) -> AsyncConnectionPool:
        url = self._urls.get(environment.slug)
        if not url:
            raise LookupError(f"no database is configured for {environment.slug}")
        key = environment.id or "production"
        async with self._lock:
            pool = self._pools.get(key)
            if pool is None:
                pool = AsyncConnectionPool(url, max_size=5, open=False)
                await pool.open()
                self._pools[key] = pool
        return pool

    async def close(self) -> None:
        for pool in self._pools.values():
            await pool.close()
        self._pools.clear()
```

Create `Databases()` when the app starts, inside the running event loop (a
FastAPI lifespan), and call `close()` when it stops. That way every worker
process opens its own connections after it is forked, and no pool is shared
between event loops. A handler then asks for its environment's pool:

```python
@app.get("/v1/projects")
async def projects(fs: Caller):
    pool = await databases.pool_for(fs.environment)
    async with pool.connection() as connection:
        rows = await connection.execute(
            "SELECT id, name FROM projects WHERE org_id = %s", (fs.principal.org_id,)
        )
        return await rows.fetchall()
```

In a Flask or Django app, use `psycopg_pool.ConnectionPool` the same way, with
a `threading.Lock` in place of the `asyncio.Lock`, and create `Databases()`
lazily on first use so each worker process opens its own pools:

```python
import json
import os
import threading

from farthershore_backend import Environment
from psycopg_pool import ConnectionPool

_urls: dict[str, str] = json.loads(os.environ.get("DATABASE_URLS_JSON", "{}"))
_pools: dict[tuple[int, str], ConnectionPool] = {}
_lock = threading.Lock()


def pool_for(environment: Environment) -> ConnectionPool:
    url = _urls.get(environment.slug)
    if not url:
        raise LookupError(f"no database is configured for {environment.slug}")
    # The process id keeps a forked worker from reusing its parent's pool.
    key = (os.getpid(), environment.id or "production")
    with _lock:
        pool = _pools.get(key)
        if pool is None:
            pool = _pools[key] = ConnectionPool(url, max_size=5)
    return pool
```

Keep filtering by organization inside each database: separate environments do
not replace checking who the caller is.

### Neon branches

Neon branches can be chosen by the branch the preview follows. Keep each
branch's connection string under its branch name, choose production
explicitly, and treat a branch with no entry as an error:

```python
def neon_url_for(environment: Environment, urls: dict[str, str]) -> str:
    selector = "production" if environment.is_production else environment.branch
    url = urls.get(selector) if selector else None
    if not url:
        raise LookupError(f"no Neon branch is configured for {environment.slug}")
    return url
```

Use it in place of the slug lookup above; the pools are still kept per
environment id. Give each preview branch its own database role instead of
reusing production's.

### Webhooks

A webhook handler chooses its database the same way, per event:

```python
@fs.on(EventType.SUBSCRIPTION_CREATED)
async def subscription_created(event):
    pool = await databases.pool_for(event.environment)
    async with pool.connection() as connection:
        await connection.execute(
            "INSERT INTO webhook_inbox (delivery_id, payload) VALUES (%s, %s) "
            "ON CONFLICT (delivery_id) DO NOTHING",
            (event.id, json.dumps(event.data)),
        )
```

### Testing isolation

The test kit signs for previews and for keys of each scope, so you can prove
that one environment never reaches another's data:

```python
def test_environments_do_not_share_data():
    platform = FakePlatform()
    staging = platform.preview("staging", branch="release/next")
    client = create_app(platform.client()).test_client()

    for environment in (None, staging, None):
        headers = platform.sign(
            "POST", "/v1/projects", caller=member("org_1", "mem_1"), environment=environment
        )
        client.post("/v1/projects", headers=headers)
        event = platform.sign_webhook(
            EventType.SUBSCRIPTION_CREATED,
            {"subscriptionId": "sub_1", "compiledPlanId": None},
            environment=environment,
        )
        client.post("/_fs/webhooks", data=event.body, headers=event.headers)

    assert rows_in("production") == 2
    assert rows_in("staging") == 1
```

`platform.production` is the production label, and
`platform.serve_only(staging)` narrows the key to the environments you name,
to test that the others are refused.

## Versioning

This package follows [semantic versioning](https://semver.org). While it is
below `1.0.0`, a minor release may include breaking changes; they are called
out in the [changelog](CHANGELOG.md).

## Resources

- [Farther Shore documentation](https://docs.farthershore.com)
- [Python API template](https://github.com/farther-shore/api-template-python)
- [Backend SDKs for other languages](https://docs.farthershore.com)

## Contributing

This repository is published from Farther Shore's main source tree, and each
release replaces its contents. Please open an issue rather than a pull request.

The tests live in this repository and are not part of the installed package.
To run them:

```sh
pip install -e . --group dev
pytest
```

## License

MIT. See [LICENSE](LICENSE).
