# Farther Shore Backend SDK for Python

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
integrations for [FastAPI](#fastapi), [Flask](#flask), [Django](#django),
[Django REST Framework](#django-rest-framework), [Litestar](#litestar) and
[Quart](#quart), and a recipe for [aiohttp](#aiohttp).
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

- Python 3.11 or later (CPython; the free-threaded 3.14 build is tested).
- A Farther Shore business with a backend, and that backend's secret key
  (`fsrt_live_...` or `fsrt_test_...`).
- Version 0.4.0 or later of this package. Earlier versions cannot verify the
  signatures the platform sends today.

## Installation

```sh
pip install farthershore-backend
```

The framework integrations need only the framework itself. An extra pins a
version this SDK is tested with:

```sh
pip install "farthershore-backend[fastapi]"
# or [starlette], [flask], [django], [drf], [litestar], [quart]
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

| Attribute           | What it holds                                                                      |
| ------------------- | ---------------------------------------------------------------------------------- |
| `principal`         | The caller: `org_id` plus a member or a service account. `None` if there is none.  |
| `permissions`       | The caller's permissions.                                                          |
| `environment`       | Which of your business's environments the request was made in.                     |
| `environment_epoch` | The version of that environment. It changes when one is deleted and created again. |
| `request_id`        | The request's id across the platform, for logs and support.                        |
| `signed_context`    | The subscription, plan and subscriber the request is served under.                 |
| `report_url`        | Where to report [usage that outlives the request](#background-usage-no-request).   |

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
- `properties` break usage down in analytics by something you do not price by,
  such as `{"region": "eu", "cached": True}`. They are booleans or text of up
  to 64 bytes on one line, up to 3 on a measurement, and need no declaration.
  They need a `meter` and `values`: beside `units_consumed` alone they are left
  out with a logged warning. A request carries up to 50 measurements, one for
  each meter and set of properties. Past that, the properties are left out with
  a logged warning and the usage is still reported.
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
is delivered with one signed call to the address the gateway signed into the
request. The same goes for work that finishes after the handler returns: keep
the context and report from there.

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
background and never holds the response open. `meter.end()` reports the total
earlier, and `meter.abort()` does the same for a stream you cut short: what was
added is still reported.

Under WSGI a server learns that a client went away only when a write fails, so
a stream that stops writing is settled when the server next writes or closes
the response.

### Background usage: no request

Some usage has no request behind it: a running sandbox, stored data, a nightly
job. Declare it in your business with `fs.backgroundUsage()`, save who it is
for when the customer starts the work, and report while it runs:

```python
from datetime import datetime, timezone

from farthershore_backend import Client, Usage

fs = Client()


def start_sandbox(caller, sandbox):
    """Handle the request that starts the work."""
    sandbox.subscriber_id = caller.signed_context.subscriber_id
    sandbox.report_url = caller.report_url
    sandbox.save()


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

Any verified request of that customer has the right `report_url`. The amount is
the same `Usage` a request reports. It is drawn from the same balance and
counted against the same limits as the customer's requests. The work has already
happened, so a report is counted even when nothing is left, and `stop` tells you
to end the work. `stop_reason` is a `BackgroundUsageStopReason`. The work can
only stop when a report is answered, so report often.

`ReportError` means the usage is not confirmed. When its `platform_status` is
`None`, 429 or 5xx, report it again with the same `event_id`, within 7 days of
`occurred_at`: the same `event_id` never counts twice. Any other status is a
refusal: keep the report and fix its cause first.
In async code, await `report_background_usage_async`.

### Analytics events

Usage is what you bill. An event is anything else worth counting: an export, a
search, a failed import. Track it from a handler and chart it later. Events are
never billed and need no declaration in your business.

```python
caller.track("report.exported", {"format": "pdf", "pages": 12})
```

A name is lowercase words joined by dots. The properties describe the event:
up to 8 values, each a number, a boolean or up to 64 bytes of text on one line,
under names of lowercase letters, digits and `_`. A NumPy number or boolean is
stored as the plain value it holds. Group and filter by text; sum numbers.

`track` can never break a request. It returns `None` and never raises: an event
or a property that cannot be recorded is left out, and a warning in your logs
says which and why. The SDK sends the event to Farther Shore in the background.
Your response never waits for it, and an event tracked before a handler fails
is still sent. In an `async def` handler, `await caller.track_async(...)` is
the same call. On a host that freezes your code once it has answered, call
`fs.flush()` in a `finally` before the handler returns, or
`await fs.flush_async()` in async code: see [Serverless](#serverless).

Two keywords are optional:

```python
caller.track(
    "invoice.paid",
    {"plan": "pro"},
    dedupe_key=str(invoice.id),  # a retried request records the event once
    at=invoice.paid_at,  # when it happened
)
```

- `dedupe_key` is your name for this event, the same on every retry: the same
  name and key for the same customer records it once. Two customers can use
  the same key. The key is text, so pass an id that is a number as
  `str(invoice.id)`: with a key that is not text the event is dropped, and a
  warning says so.
- `at` is when the event happened: a `datetime` with a time zone, such as
  `datetime.now(timezone.utc)`, or a whole number of milliseconds since 1970.
  A `datetime` without a time zone drops the event, and a warning says so.
  Leave `at` out and the event is recorded as happening now. With a
  `dedupe_key`, pass `at` too, so that a retry on a later day is not counted
  again on that day.

Work with no request behind it, such as a nightly job, tracks with `fs.track`
and the customer you saved, as background usage does:

```python
fs.track(
    subscriber_id=job.subscriber_id,  # caller.signed_context.subscriber_id
    report_url=job.report_url,  # caller.report_url
    name="export.finished",
    properties={"format": "csv", "rows": 1200},
    dedupe_key=str(job.id),  # a retried job records the event once
    at=job.finished_at,
)
```

`fs.track` returns once Farther Shore has answered. In async code,
`await fs.track_async(...)` takes the same keywords.

Only events from production are kept. A preview's events are discarded
without a warning, so that test traffic stays out of your charts. A breakdown
or a filter by a property hides groups with fewer than five customers.

An event appears in analytics about a minute after it is tracked in
production:

```sh
farthershore analytics catalog fields my-business
farthershore analytics query my-business --metric "event_count(name=report.exported)" --by property.format --grain none --last 7d
```

The first command lists every event and property you sent, each with a query
that charts it.

## Webhooks

Farther Shore tells your backend about events such as a new subscription or a
failed payment by calling `POST /_fs/webhooks`. The middleware answers that
path itself: it checks that the platform signed the delivery for your secret
key, within the last minute, then calls the handler you registered for its
type.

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
- There is no webhook secret to store or rotate: a delivery's signature is
  checked against the secret key you already have.
- A delivery that is refused never reaches a handler. Register `@fs.on_rejected`
  to log or count refusals: it receives a `WebhookRejection` with the `reason`
  that was answered and a `detail` that says exactly what was wrong. An observer
  never changes the answer, even when it raises.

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
`503`, so the platform sends it again. Observe acknowledged repeats with
`@fs.on_duplicate`.

### Receiving webhooks somewhere else

To receive webhooks on an endpoint of your own, check a delivery yourself:

```python
from farthershore_backend import WebhookVerificationError, verify_webhook

try:
    delivery = verify_webhook(raw_body, headers, secret_key)
except WebhookVerificationError as error:
    ...  # answer 401; error.reason is a WebhookVerificationReason
```

It takes the same secret key as the client. The result says which business,
environment and event type the delivery is for; comparing those with your own
is up to you. `error.detail` says exactly what was wrong, for your logs.

## Frameworks

Every integration takes the client you created; none creates one for you.
Create one `Client` per process and pass it everywhere.

Three rules hold in every framework:

- **The SDK's middleware is outermost.** It refuses a request before any other
  middleware has read it, and it removes the platform's headers, so nothing
  further in can take a caller's identity from a header. Each framework orders
  its middleware its own way; each section below says where to put it.
- **Nothing reads the body before it.** A body that middleware in front
  already read is refused with `400 raw_body_unavailable`: under WSGI when the
  request declares its length, in Django when the request's stream was read,
  and under ASGI when nothing of the body is left to receive. A body sent
  with no `Content-Length` and read in front of the SDK under WSGI cannot be
  told from a request with no body, so the SDK verifies an empty one.
- **A refusal has one shape.** A request the SDK refuses, and a
  `FartherShoreError` that `require_principal` or a permission helper raises in
  your handler, is answered with the error's status and `{"error": "<code>"}`.
- **A failed request is not billed.** Usage a handler reported before it failed
  with an unhandled exception is dropped: the caller got a `500`, not a result.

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
The dependencies are coroutines, so FastAPI runs them on the event loop with no
hop to a worker thread.

Starlette and FastAPI run the middleware added **last** first. Call
`app.add_middleware(FartherShoreMiddleware, client=fs)` after every other
`add_middleware`, so that it is outermost.

### ASGI and Starlette

`FartherShoreMiddleware` is a plain ASGI middleware. In Starlette, list it first
in `middleware=[...]`, which makes it outermost.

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

`get_context` takes a request or a raw ASGI scope.

A WebSocket handshake is verified the same way as a request. A refused
handshake is answered with the usual status and `{"error": "<code>"}` where the
server supports answering a handshake over HTTP (uvicorn and hypercorn do);
elsewhere the connection is closed with code 1008, which the caller sees as a
`403`.

An app with no middleware list of its own is wrapped instead:
`app = FartherShoreMiddleware(app, client=fs)`. Do not wrap a Starlette or
FastAPI app this way if you can add the middleware: their own error handling
then sits inside the SDK's, and answers an error your handler raised before the
SDK sees it. If you must, register the SDK's handler so that a refusal still
has its shape:

```python
from farthershore_backend import FartherShoreError
from farthershore_backend.asgi import refuse

app.add_exception_handler(FartherShoreError, refuse)
```

The gateway signs the request path exactly as it sent it. uvicorn, hypercorn,
daphne and granian hand that path to the SDK as the ASGI `raw_path`. An adapter
that provides only the decoded path cannot verify a path that contains an
encoded slash (`%2F`); Mangum, on AWS Lambda, is one. See
[Serverless](#serverless).

### Litestar

Litestar runs its own middleware only for a route it matched, and answers
every exception itself. So wrap the app, and add the plugin, which makes
Litestar answer the SDK's errors in their own shape:

```python
from litestar import Litestar, Request, get

from farthershore_backend import Client, require_principal
from farthershore_backend.litestar import (
    FartherShore,
    FartherShoreMiddleware,
    get_context,
    requires,
)

fs = Client()


@get("/v1/me")
async def me(request: Request) -> dict[str, str]:
    caller = require_principal(get_context(request))
    return {"org": caller.principal.org_id}


@get("/v1/reports", guards=[requires("reports:read")])
async def list_reports() -> list[str]:
    return []


litestar = Litestar([me, list_reports], plugins=[FartherShore()])
app = FartherShoreMiddleware(litestar, client=fs)
```

Serve `app`. `requires(permission)` is a Litestar guard. Litestar refuses bodies
over `request_max_body_size` (10 MB by default, just under the platform's
10 MiB ceiling).

### Quart

```python
from quart import Quart, jsonify

from farthershore_backend import Client, Usage, require_principal
from farthershore_backend.quart import FartherShore, get_context, requires

fs = Client()
app = Quart(__name__)
FartherShore(app, client=fs)


@app.post("/v1/widgets")
async def create_widget():
    caller = require_principal(get_context(), permission="widgets:write")
    caller.report(Usage(meter="widgets", values={"created": 1}))
    return jsonify(org=caller.principal.org_id)


@app.get("/v1/reports")
@requires("reports:read")
async def list_reports():
    return jsonify(reports=[])
```

The extension wraps `app.asgi_app`, so it is outside everything Quart runs.
With an application factory, create `FartherShore(client=fs)` once and call
`init_app(app)`. Put `@requires` under the route decorator.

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
`init_app(app)`. Flask's request parsing works as usual. The extension wraps
`app.wsgi_app`; if you wrap it yourself as well (`ProxyFix`, for example), call
`FartherShore` last so that it stays outermost.

`requires(permission)` guards one view. Put it under the route decorator:

```python
from farthershore_backend.flask import requires


@app.get("/v1/reports")
@requires("reports:read")
def list_reports():
    return jsonify(reports=[])
```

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

`requires(permission)` guards one view, sync or async:

```python
from farthershore_backend.django import requires


@requires("reports:read")
def list_reports(request):
    return JsonResponse({"reports": []})
```

The middleware works under WSGI and ASGI, with sync and async views. Without a
`FARTHERSHORE_CLIENT` setting it raises `ConfigurationError` at startup.

Creating a client needs the secret key, and Django imports your settings for
commands that have none: `collectstatic` in an image build, `makemigrations`
in CI. Name a function instead, and the client is created when Django loads
its middleware, which those commands never do:

```python
# settings.py
FARTHERSHORE_CLIENT = "myproject.farthershore.client"
```

```python
# myproject/farthershore.py
from functools import cache

from farthershore_backend import Client


@cache
def client() -> Client:
    return Client()
```

The setting takes a client, a function that returns one, or the dotted path of
either. Call the same `client()` wherever else you need it.

- Requests from the gateway carry no CSRF token. Mark API views
  `@csrf_exempt`, or leave `CsrfViewMiddleware` out of an API-only project.
- Django refuses bodies larger than `DATA_UPLOAD_MAX_MEMORY_SIZE` (2.5 MB by
  default). Raise it if your API accepts larger JSON bodies; the platform's
  ceiling is 10 MiB.
- Under WSGI, Django itself reads an upload sent without a `Content-Length`
  (chunked) as empty. Serve chunked file uploads under ASGI.

#### Django REST Framework

The middleware has verified the request before any view runs. Two small classes
give Django REST Framework its own names for the result
(`pip install "farthershore-backend[drf]"`):

```python
from rest_framework.response import Response
from rest_framework.views import APIView

from farthershore_backend import Usage
from farthershore_backend.drf import FartherShoreAuthentication, requires


class Widgets(APIView):
    authentication_classes = (FartherShoreAuthentication,)
    permission_classes = (requires("widgets:write"),)

    def post(self, request):
        request.auth.report(Usage(meter="widgets", values={"created": 1}))
        return Response({"org": request.auth.principal.org_id})
```

- `request.auth` is the verified `Context`. `request.user` stands for the
  caller and holds its `principal`; it is not a Django user, because the caller
  is your customer's member or service account, not a row in your database.
- `requires()` with no permission requires any caller. Its refusals are the
  SDK's (`401 principal_required`, `403 permission_denied`), in the usual shape.
- Set both as project defaults with `DEFAULT_AUTHENTICATION_CLASSES` and
  `DEFAULT_PERMISSION_CLASSES`. Leave `SessionAuthentication` out: it enforces
  CSRF, and a request from the gateway carries no token.
- Parsers, serializers, throttles and viewsets work as usual.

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

The middleware hands a server's own file wrapper (`wsgi.file_wrapper`) back
untouched, so the server can still send the file itself, and a body with a
known length keeps it. A framework that answers an unhandled exception inside
the app never lets a wrapper see it: call
`farthershore_backend.wsgi.abandon(environ)` from its error hook to drop the
usage that request reported. The Flask and Django integrations do.

### aiohttp

aiohttp is neither ASGI nor WSGI, so it has no integration module. This
middleware is the whole of one:

```python
from aiohttp import web

from farthershore_backend import Client, FartherShoreError, IncomingRequest, adapter

fs = Client()
CONTEXT = "farthershore"
RESPONSE = "farthershore.response"


def refusal(error):
    status, body = adapter.refusal(error)
    return web.Response(status=status, body=body, content_type="application/json")


@web.middleware
async def farthershore(request, handler):
    headers = {name.lower(): value for name, value in request.headers.items()}
    body = await request.read()  # aiohttp keeps it: a handler can read it again
    # The target exactly as sent. aiohttp's parsed URL re-encodes it.
    path, _, query = request.raw_path.partition("?")
    if fs.public_path(path) == adapter.WEBHOOK_PATH:
        answer = await fs.handle_webhook_async(request.method, headers, body)
        return web.json_response(answer.body, status=answer.status, headers=answer.headers)
    state = adapter.ResponseState()
    try:
        context = await fs.verify_request_async(
            IncomingRequest(
                method=request.method,
                path=path,
                raw_query=query,
                headers=headers,
                body=body,
                response=state,
            )
        )
    except FartherShoreError as error:
        return refusal(error)
    request[CONTEXT], request[RESPONSE] = context, state
    try:
        response = await handler(request)
    except FartherShoreError as error:
        adapter.abandon(state, context)
        if not adapter.answers(error):
            raise
        return refusal(error)
    except web.HTTPException as answer:
        # aiohttp raises its own responses. A 404 is an answer; a 500 is not.
        if answer.status >= 500:
            adapter.abandon(state, context)
        else:
            context.finish()
        raise
    except BaseException:
        adapter.abandon(state, context)
        raise
    context.finish()
    return response


async def add_usage(request, response):
    state = request.get(RESPONSE)
    if state is not None:
        response.headers.update(state.start())


app = web.Application(middlewares=[farthershore], client_max_size=10 * 1024 * 1024)
app.on_response_prepare.append(add_usage)
```

In a handler, `require_principal(request["farthershore"])` gives the caller.
List the middleware first. Two things differ from the built-in integrations:
the platform's `x-fs-*` request headers stay visible to your handlers (never
read identity from them; read the context), and `client_max_size` must be
raised from aiohttp's 1 MiB default to accept bodies up to the platform's
10 MiB ceiling.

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

Before you read a body, call `fs.check_signature()` (or
`check_signature_async()`) with the same request, its `body` still unset. It
proves the signature from the headers alone, so nothing is buffered for a
sender without a valid one. Pass what it returns as `proof` when you verify
and the signature is not checked twice.

## Configuration

Every option is a keyword argument in code. **Only the secret key comes from
the environment**, and only when you do not pass `secret_key`.

| Argument        | Type                           | Default                        | Purpose                                                                         |
| --------------- | ------------------------------ | ------------------------------ | ------------------------------------------------------------------------------- |
| `secret_key`    | `str`                          | the `FS_SECRET_KEY` variable   | Your backend's secret key.                                                      |
| `api_url`       | `str`                          | `DEFAULT_API_URL`              | The Farther Shore API. Change it only for non-production.                       |
| `backend`       | `str`                          | the one the key is for         | The slug or id of the one backend this process is.                              |
| `environment`   | `EnvironmentSelector` or `str` | every one the key serves       | The one environment this process serves.                                        |
| `base_path`     | `str`                          | none                           | The path of this backend's origin, such as `/api`, when your host passes it on. |
| `nonce_store`   | `NonceStore`                   | in memory, this process        | Where accepted request ids are remembered.                                      |
| `webhook_store` | `WebhookStore`                 | none                           | Where handled webhook deliveries are remembered.                                |
| `instance_id`   | `str`                          | none                           | Names this process, such as a pod name, in its health.                          |
| `logger`        | `logging.Logger`               | the `farthershore_backend` one | Where warnings go.                                                              |
| `http_client`   | `HTTPClient`                   | the standard library, pooled   | The function the SDK calls the Farther Shore API with.                          |
| `trusted_roots` | `Sequence[PlatformRoot]`       | `PINNED_PLATFORM_ROOTS`        | Whose signatures are trusted. Only tests change it.                             |

An option the client cannot honour raises `ConfigurationError` when the client
is created. A missing or malformed secret key raises `FartherShoreError` with
`missing_token` or `invalid_token`.

The SDK logs through the standard `logging` module. It never prints and never
configures logging. It warns when a request is refused, with the error code and
an explanation but no header, key or body, and when usage could not be
delivered. It logs an error, with the delivery id and event type, when one of
your webhook handlers or your webhook store fails. The default HTTP client does not read proxy settings from
the environment; to route the SDK's calls through a proxy or a client you
already use, pass `http_client`: a function from `HTTPRequest` to
`HTTPResponse`.

`base_path` is written as it appears in the URL, percent-encoded: `/caf%C3%A9`,
not `/café`. Leave it out when your host removes the prefix, with one exception:
`uvicorn --root-path /api` puts the prefix back, so set `base_path="/api"` too.

### When the platform is down

Requests are verified without calling the platform. The client only refreshes
its configuration now and then. When that fails, requests go on with the
configuration it has for five more minutes: a request waits up to 2 seconds
for the refresh, and the next try comes 30 seconds later. A request that cannot
be served without a load, because there is no configuration yet or it names a
route or environment the client does not know, waits up to 10 seconds and is then
refused. If the platform rejects the secret key, every request is refused until
it accepts the key again.

The configuration loads on a short-lived background thread, so that a slow
network cannot hold a request longer than that. A custom `http_client` is called
on that thread.

### Environments

By default a client serves every environment its secret key serves: one
deployment handles production and every preview. When each environment has its
own deployment, say in code which backend and which environment it is:

```python
from farthershore_backend import Client, preview, production

fs = Client(backend="api", environment=production())
fs = Client(backend="api", environment=preview("staging"))  # its name, slug or id
```

Such a client is for exactly that one deployment. A request for another backend
is refused with `route_mismatch`. A request or webhook for another environment,
or for an environment that was since deleted and created again under the same
name, is refused with `environment_mismatch`. `environment` also takes the name
as a string, `"production"` or a preview's, which suits a value your own
settings already hold. The SDK reads no variable but the secret key.

`environment` without `backend` only narrows what the key serves; it never
widens it. A preview name that fits two environments, because one preview's name
is another's slug, selects neither: use the slug or id. `backend` always needs `environment`. A list, an empty name or a
wildcard such as `"*"` raises `ConfigurationError`.

A process stays the deployment it started as. If the platform's configuration
ever comes back for another business, backend or environment, the SDK refuses it
with `environment_mismatch` and never switches over.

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
middleware answers an error that has a status with `{"error": "<code>"}`, plus
the string fields in `details`; an error without a status propagates to your
code. A `ReportError` carries `reason` and the platform's answer instead of a
code, and a `WebhookVerificationError` carries a `WebhookVerificationReason`.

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
| `unknown_key_id`              | 401    | The request was signed for another secret key than this backend's.           |
| `jwks_unavailable`            | 401    | The configuration could not be loaded.                                       |
| `bad_signature`               | 401    | The signature or its certificate does not match the request.                 |
| `body_hash_mismatch`          | 401    | The body is not the one that was signed, or could not be read.               |
| `route_mismatch`              | 401    | The request was signed for another business or backend.                      |
| `clock_skew`                  | 401    | Not used by this version.                                                    |
| `expired_signature`           | 401    | The request is over a minute old, or its certificate has expired.            |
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
| `webhook_secrets_unavailable` | 503    | Not used by this version.                                                    |
| `webhook_secret_missing`      | 503    | Not used by this version.                                                    |
| `method_not_allowed`          | 405    | A webhook delivery used a method other than `POST`.                          |
| `payload_too_large`           | 413    | A webhook body is larger than the limit.                                     |
| `raw_body_unavailable`        | 400    | The request or webhook body was read before the SDK saw it.                  |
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

A refused signature may say more in `error.details["reason"]`, which is a
`SignatureRefusalReason` and is also in the response body, as in
`{"error": "unknown_key_id", "reason": "key_not_authorized"}`:

| Reason                  | With                | What to do                                                                  |
| ----------------------- | ------------------- | --------------------------------------------------------------------------- |
| `key_not_authorized`    | `unknown_key_id`    | Check that `FS_SECRET_KEY` is this backend's current key.                   |
| `unknown_platform_root` | `bad_signature`     | Upgrade this package: the platform now signs under a root it does not know. |
| `certificate_expired`   | `expired_signature` | Check the host's clock.                                                     |
| `certificate_invalid`   | `bad_signature`     | Nothing: the request did not come from the platform.                        |

Every other fixed value is a typed `str` enum too: it compares equal to,
prints as and serializes as its wire string. `SubjectKind`, `MemberVia`,
`CredentialKind`, `EnvironmentKind`, `Transport`, `ReplayMode`,
`WebhookEventType`, `WebhookClaimState`, `WebhookVerificationReason`,
`SignatureRefusalReason` and `WebhookOutcome`. Your own data stays a string:
meter and measure names, permissions, preview slugs.

## Testing

`farthershore_backend.testing` stands in for Farther Shore, so your tests need
no network and no real key. It signs requests and webhooks the way the platform
does, under a root of its own, and shows you the usage your handlers reported.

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

To check what a handler tracked, flush the client, then read the fake
platform's tracked events:

```python
def test_export_is_tracked():
    platform = FakePlatform()
    fs = platform.client()
    client = create_app(fs).test_client()

    headers = platform.sign("POST", "/v1/reports/export", caller=member("org_1", "mem_1"))
    client.post("/v1/reports/export", headers=headers)

    fs.flush()
    (event,) = platform.tracked
    assert event.name == "report.exported"
    assert event.properties == {"format": "pdf", "pages": 12}
    assert event.subscriber_id == "org_1"
```

- `sign` returns the headers the gateway adds; send them unchanged with any
  test client. Sign as a service account with `service(...)`, or with no
  caller by leaving `caller` out.
- `platform.client(**options)` builds a `Client` wired to the fake platform;
  it takes the same options as `Client` and trusts the fake platform's root. A
  client you build yourself needs `trusted_roots=platform.trusted_roots`.
- `platform.reports` holds usage delivered after a response started.
- `platform.tracked` is a list of `TrackedEvent`: an event's `name`,
  `properties`, `id` and `at`, its customer as `subscriber_id` and, when a
  request tracked it, that request as `request_id`. An event is listed once
  however often it was sent, as analytics counts it. Two events from one
  request are sent separately and can arrive in either order.
- `platform.sign_webhook(WebhookEventType.SUBSCRIPTION_CREATED, data)` builds a
  signed webhook delivery.
- `platform.preview("staging")` and `platform.production` sign for an
  environment; `platform.serve_only(...)` narrows the key, to test that other
  environments are refused.
- To test a client with an exact target, set `platform.backend_slug` to the
  `backend` your app passes. `sign(environment_epoch=2)` signs for an
  environment that was deleted and created again.
- `sign(key_ids=[...])` and `sign_webhook(..., key_ids=[...])` sign for another
  secret key, and `sign(backend_id=...)` for another backend, to test that your
  app refuses them.
- To test a server running in another process, give both sides
  `FakePlatform(signing_seed=...)` with the same seed.

## Concurrency and deployment

### Sharing one client

One client serves blocking and `async` code, and is safe to share across every
thread and task in a process. Create it once, at startup, and pass it to the
middleware. Creating it makes no network call: it loads its configuration on
the first request, and once loaded, verifying a request makes no network call
(about 130 microseconds). Bodies over 256 KiB are hashed in a worker thread, and
every call to the platform runs off the event loop.

Methods that may call the platform come in two forms; the middleware picks the
right one:

| Blocking              | For `async` code                  |
| --------------------- | --------------------------------- |
| `fs.ready()`          | `await fs.ready_async()`          |
| `fs.close()`          | `await fs.close_async()`          |
| `fs.flush()`          | `await fs.flush_async()`          |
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

**Replay protection.** A signed request is valid for about a minute. Each
process remembers the request ids it has accepted, in memory, which stops a
replay against the same process. With several processes, a captured request
can be accepted once by each of them. To accept it once in total, share the
store and keep each id for at least **70 seconds** (the 60-second window, plus
the 5 seconds of clock difference the SDK allows on either side):

```python
class RedisNonces:
    def __init__(self, redis) -> None:
        self.redis = redis

    def check_and_remember(self, request_id: str) -> bool:
        stored = self.redis.set(f"fs:nonce:{request_id}", 1, nx=True, ex=70)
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

Every app does the same three things, wherever its framework puts them: call
`ready()` once the process serves requests, answer a readiness probe from
`is_ready`, and call `close()` after the server has stopped accepting requests.
In FastAPI and Starlette that is the lifespan:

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
  it also compares them with the routes your business declares. The platform
  records a difference and does nothing else with it, so log the `in_sync` of
  the result; it never stops your app from starting. `routes(app)` lists the
  routes for FastAPI, Starlette and Flask, those of included routers and mounted
  apps too; elsewhere pass `(method, path)` pairs.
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

An ASGI lifespan belongs to the app the server runs. Starlette, FastAPI,
Litestar and Quart apps keep theirs when the SDK wraps them: the middleware
passes lifespan events through. Litestar takes `on_startup=[...]` and
`on_shutdown=[...]`; Quart has `@app.before_serving` and `@app.after_serving`.

Flask and Django have no lifespan. Under gunicorn, use the server's hooks in
`gunicorn.conf.py`, which run in each worker, after the fork:

```python
from myproject.farthershore import client


def post_worker_init(worker):
    client().ready()


def worker_exit(server, worker):
    client().close()
```

Under any other WSGI server, call `ready()` where the app is created, and
register the close for when the process exits:

```python
import atexit

fs.ready()
atexit.register(fs.close)
```

`ready()` makes a network call. Not at import time in a server that forks
after loading the app (gunicorn `--preload`, uWSGI without `lazy-apps`): there,
use the server's per-worker hook.

### Serverless

A host that freezes the process between requests (AWS Lambda, and anything
else that scales to zero) breaks one assumption: that work started during a
request can finish after it. Usage sent in the response's headers is not
affected. Everything else is: streamed usage, a late `report`, background
usage and every tracked event are delivered by a background thread, and a
frozen process delivers nothing.

On a host that freezes your code once it has answered, call `fs.flush()` before
the handler returns. It waits for the deliveries in flight when it is called
and leaves the client open. Call it in a `finally`, so that a handler that
fails still delivers its usage and events:

```python
from mangum import Mangum

asgi = Mangum(app, lifespan="off")


def handler(event, context):
    try:
        return asgi(event, context)
    finally:
        fs.flush()
```

- `flush(timeout=30.0)` returns `False` if deliveries were still in flight when
  the timeout passed; they continue when the process next runs. Keep the
  timeout under what is left of the function's own.
- Do not call `close()` per request: a closed client reports the process as
  stopping.
- Every instance starts with an empty memory, so share the replay store (see
  [Replicas and replay protection](#replicas-and-replay-protection)), and
  expect the first request of a cold start to load the configuration.
- Mangum gives the app the decoded path only. A request whose path contains an
  encoded slash (`%2F`) cannot be verified there and is refused with
  `bad_signature`; every other path, encoded or not, verifies.
- A streamed response needs a host that streams. Behind a buffering one the
  response arrives whole, and its usage is still delivered by `flush()`.

## Versioning and support

This package follows [semantic versioning](https://semver.org). While it is
below `1.0.0`, a minor release may include breaking changes; each is listed in
the [changelog](CHANGELOG.md). Fixes go to the newest minor release only. The
package supports Python 3.11 and every newer release; raising the minimum is a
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
