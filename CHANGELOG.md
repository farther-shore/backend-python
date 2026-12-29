# Changelog

## [Unreleased]

## [0.5.1] - 2026-12-29

### Changed

- The `fastapi` extra allows `opentelemetry-api` 1.46, except 1.46.0, on which
  FastAPI releases before 0.165.2 fail every request. With FastAPI older than
  0.165.2 it prints a deprecation warning, so a test suite that turns warnings
  into errors needs a newer FastAPI or `opentelemetry-api<1.46`.

## [0.5.0] - 2026-12-28

### Added

- `ctx.track("report.exported", {"format": "pdf", "pages": 12})` records that
  something happened, for analytics. Events are never billed and need no
  declaration. An event takes up to 8 properties (text of up to 64 bytes on
  one line, numbers and bools, NumPy's included), and optionally `at` (a
  datetime with a time zone, or milliseconds since 1970) and `dedupe_key`,
  which is text: the same name and key for the same customer records the event
  once, two customers can use the same key, and an empty key is no key. With a
  `dedupe_key`, pass `at` too, so that a retry on a later day is not counted
  again on that day.
  It never raises: what cannot be recorded is left out with one logged
  warning. A name in a warning is in quotes, on one line and cut to 64
  characters, so it cannot break a log line. The SDK sends the event to
  Farther Shore in the background. Your response never waits for it, and an
  event tracked before a handler fails is still sent. Events are sent on
  threads of their own, so they never delay usage.
  `await ctx.track_async(...)` is the same call for async code.
- `fs.track(subscriber_id=..., report_url=..., name=...)` and
  `await fs.track_async(...)` record an event with no request, such as from a
  background job, beside `fs.report_background_usage()`. They never raise and
  need no startup call.
- `FakePlatform.tracked` lists the events a backend tracked, for your tests:
  flush the client, then read it. Each is a
  `farthershore_backend.testing.TrackedEvent` that names its customer
  (`subscriber_id`) and, when a request tracked it, the request
  (`request_id`). An event is listed once however often it was sent.
- `Usage(properties=...)` takes up to three values, each a boolean or text of
  up to 64 bytes on one line, that describe a measurement for analytics. They
  are never rated and need no declaration. One that cannot be stored, or that
  comes with `units_consumed` alone and so with no measurement to describe, is
  left out with a logged warning. So are all of a request's properties when they
  would split its usage into more than 50 measurements. The usage is still
  reported.

### Changed

- `fs.flush()` and `await fs.flush_async()` also wait for tracked events, and
  wait only for what is in flight when they are called. Call one in a `finally`
  before a handler returns on a host that freezes your code once it has
  answered, so that a handler that fails still delivers.
- Usage reported after the response has started names the request's customer,
  route and plan, and when it was reported, so that it appears in analytics on
  the right day and plan even when it is retried.

## [0.4.0] - 2026-12-27

This release verifies the signatures the platform sends today. Earlier versions
refuse every live request and webhook, so upgrade. Nothing has to change for a
backend that only creates a `Client()`, unless it uses something listed under
"Changed" or "Removed".

### Added

- `Client(backend="api", environment=production())` says which one backend and
  environment a process is. A request for any other is refused, and so is one
  for an environment that was deleted and created again under the same name.
  Also new: `production()` and `preview(name)`, which takes the preview's name,
  slug or id. A name that fits two previews selects neither.
- `Client(base_path="/api")` serves a backend whose origin has a path, such as
  `https://example.com/api`. The gateway signs the path your customer called, so
  every request, webhook and usage report was refused when your host passed the
  prefix on. Write it percent-encoded, as in the URL. `client.public_path(path)`
  gives a custom adapter the path without it.
- `ctx.report_url` is where usage for that customer is reported, and
  `ctx.environment_epoch` is the version of the environment the request was
  served in. `report_background_usage` now reaches the platform: pass it the
  `report_url` you saved from a request.
- `error.details["reason"]` and the response body say precisely why a signature
  was refused, as a `SignatureRefusalReason`.
- `Client.on_rejected` observes webhook deliveries refused before a handler ran,
  as a `WebhookRejection`, and `Client.on_duplicate` observes repeats that a
  `webhook_store` recognised.
- `WebhookVerificationError.detail`, and the `business_id`, `environment_id` and
  `type` of the `WebhookDelivery` that `verify_webhook` returns.
- The middleware logs one warning for every request it refuses.
- `Client(trusted_roots=...)`, `PlatformRoot` and `PINNED_PLATFORM_ROOTS`. Only
  tests need them.
- Testing: `FakePlatform.sign` takes `key_ids`, `environment_epoch` and
  `report_url`; `FakePlatform.trusted_roots`, `key_id` and `backend_slug`.
- `farthershore_backend.adapter.log_refused` and `quote_path`, for a custom
  adapter.
- `fs.flush()` and `await fs.flush_async()` wait for usage still being
  delivered and leave the client open. Call one before a handler returns on a
  host that freezes the process between requests, such as AWS Lambda. Both take
  `timeout` (30 seconds by default) and return `False` if deliveries were still
  in flight.
- `fs.check_signature()` and `await fs.check_signature_async()` prove a
  signature from the headers alone, for an integration of your own to call
  before it reads a body. Pass the result as `IncomingRequest(proof=...)` and
  `verify_request` does not repeat the work.
- `FakePlatform.sign(sent_as=...)` signs a request whose signature does not
  verify.
- Integrations for Litestar (`farthershore_backend.litestar`), Quart
  (`farthershore_backend.quart`) and Django REST Framework
  (`farthershore_backend.drf`), with the extras `[litestar]`, `[quart]` and
  `[drf]`. Litestar and Quart run the same conformance cases as the others.
- `requires(permission)` for Flask and Django views, matching FastAPI's.
- `farthershore_backend.asgi.refuse`, an exception handler for a Starlette or
  FastAPI app that is wrapped from outside, and `asgi.abandon` and
  `wsgi.abandon` for a framework that answers unhandled exceptions itself.
- `FARTHERSHORE_CLIENT` in Django settings may be a function that returns the
  client, or the dotted path of one, so that settings can be imported without
  the secret key.
- A README recipe for aiohttp, and sections on middleware order, startup and
  shutdown outside FastAPI, and serverless hosts.

### Changed

- **Breaking:** a signed request is valid for 60 seconds, with 5 seconds of
  clock difference, instead of 300. A shared `nonce_store` needs to keep each id
  for 70 seconds, not 605. A longer time still works.
- When the platform cannot be reached, the cached configuration keeps working for
  five minutes after its refresh was due, not five minutes after it was loaded.
  A due refresh holds a request for at most 2 seconds, name lookup included, and
  after a failed one the next waits 30 seconds, not 5. The configuration loads on
  a short-lived thread of its own, so a custom `http_client` is called there.
- Once the platform rejects the secret key, or answers for another deployment,
  every request is refused until a load succeeds. The cached configuration used
  to be served until its next refresh.
- `HTTPRequest.timeout` covers connecting, sending and reading the body together
  in the default HTTP client, not each read. It does not cover name lookup, and
  a host with several addresses gets that long to connect to each.
- The `fastapi` extra leaves out FastAPI 0.137.0 and 0.137.1, whose included
  routes cannot be listed. Use 0.137.2 or newer, or an older version.
- **Breaking:** a request outside that window is always refused with
  `expired_signature`. `clock_skew` is no longer used. A signature that cannot
  be decoded is refused with `bad_signature`, not `malformed_signature`.
- **Breaking:** `verify_webhook(body, headers, secret_key)` takes the backend's
  secret key instead of a list of signing secrets, and has no
  `tolerance_seconds`.
- **Breaking:** a webhook body that is not JSON is refused with
  `no_matching_signature` (401) instead of `invalid_json` (400).
- **Breaking:** a process is one backend. A key attached to several backends
  used to accept requests for all of them; now a request for any but the
  client's own is refused with `route_mismatch`.
- A process stays the deployment it started as. A refreshed configuration for
  another business, backend or environment is refused with
  `environment_mismatch`.
- Usage reported after the response starts goes to the address signed into the
  request.
- The integrations prove the signature from the headers before they read the
  request body. A request without a valid signature is refused with its `401`
  whatever its size, where one with a body over 10 MiB was answered `413`. A
  changed body signed for another secret key is `unknown_key_id`, where it
  was `body_hash_mismatch`. Django under ASGI still spools the body itself,
  before any middleware runs.
- A request whose body arrives after its signature window has closed is
  refused with `401 expired_signature`, though its headers arrived in time.
- Django: a request whose stream a middleware listed earlier read is refused
  with `400 raw_body_unavailable`. It was an unhandled `RawPostDataException`,
  a `500`.
- ASGI: a request whose body something wrapped around the middleware already
  read is refused with `400 raw_body_unavailable`. It was dropped with no
  answer.
- Under WSGI, a request body that middleware in front already read is refused
  with `400 raw_body_unavailable`. A request signed as having no body was
  verified against the nothing that was left, so a body added on the way
  passed.
- **Python 3.11 is the minimum.** Python 3.10 is no longer supported. Python
  3.15 is tested.
- **Django 5.2 is the minimum** for the Django integration.
- Flask and Django drop the usage a view reported before it failed with an
  unhandled exception, as the ASGI and WSGI middleware already did. Before, the
  usage was sent with the framework's own `500` and the caller was billed for a
  failed request.
- A refused WebSocket handshake is answered with the usual status and
  `{"error": "<code>"}` where the server supports it, rather than a bare close.
- The FastAPI dependencies are coroutines, so they no longer hop to a worker
  thread on every request.
- The WSGI middleware hands a server's own file wrapper back untouched and
  keeps the length of a body that has one.

### Removed

- **Breaking:** `Client(environments=[...])`, `EnvironmentSelector.production()`,
  `.preview()` and `.all_previews()`. Write `environment=production()` or
  `environment=preview("staging")`. To serve every preview, leave `environment`
  out and use a secret key that serves only previews.
- **Breaking:** `Client(webhook_secrets=[...])`. Remove it: webhooks are verified
  with the secret key.
- **Breaking:** testing: `FakePlatform.webhook_secret` and
  `sign_webhook(secret=...)`. Use `key_ids=[...]` to sign for another key.
- **Breaking:** `farthershore_backend.adapter.payload_too_large`. A custom
  adapter passes `None` as the body to `handle_webhook` instead.

### Fixed

- `routes(app)` lists the routes of routers added with `include_router` on
  FastAPI 0.137 and newer. They were missing, so the comparison at startup
  reported a difference that was not there.
- A refresh answered with something that is not a configuration, such as a
  proxy's HTML page, no longer refuses requests while the cached configuration
  is usable.
- A failed webhook handler, observer or store is logged with the delivery id and
  the event type.
- Django under WSGI reads a JSON body or a webhook sent without a
  `Content-Length` (chunked). Such a request was refused.
- Under WSGI, a chunked webhook somewhat over the size limit is answered with a 413. The
  connection used to be reset before the sender could read it.
- Django under an ASGI server that gives no raw path verifies a path with
  characters outside ASCII.
- Usage with only `units_consumed` can be reported after the response starts. It
  used to raise `ReportError`.
- A request signed by a clock running ahead can no longer be replayed in the
  last second it is valid.
- The README said `meter.abort()` reports nothing. It reports what was added.

## [0.3.1] - 2026-12-18

### Added

- `Client.report_background_usage` and `report_background_usage_async` report
  usage that no request caused, such as a running sandbox or stored data. The
  result says whether the customer's work should stop and what is left of their
  balance. Not available yet: this SDK does not yet read the report address from
  a verified request, so background usage reporting works only in the Node SDK
  for now.

## [0.3.0] - 2026-12-11

- A failed post-stream usage delivery now emits one warning, even if the caller has stopped waiting for the result.

## 0.2.3

### Documentation

- Added a README warning noting that this SDK is currently broken and not suitable for production use until platform signatures v2 support lands.

## 0.2.2

### Fixed

- The `fastapi` extra caps `opentelemetry-api` below 1.46, whose logging API change breaks FastAPI's own logger setup.

## 0.2.1

### Fixed

- A malformed permission token now means nothing: a requirement such as `a:` (empty verb), `*:read` (starred subject) or the empty string is denied, and a malformed or non-string grant satisfies nothing. The same rule now holds in every SDK.

## 0.2.0

The API now reads the same as the other Farther Shore backend SDKs. Breaking
changes:

- `Code` is now `ErrorCode`, `Via` is `MemberVia`, `EventType` is
  `WebhookEventType`, `Request` is `IncomingRequest`. Every fixed value is a
  `str` enum; `status_for_code(code)` gives a code's HTTP status from one
  table.
- `Usage` takes keyword arguments only, `Usage(meter=..., values=...)`, and
  raises `UsageError` when it is created malformed. A units-only report is
  `Usage(units_consumed={...})`.
- `Client` takes keyword arguments only. `transport=` is now `http_client=`
  (an `HTTPClient`); `logger=` is new. Only `FS_SECRET_KEY` is read from the
  environment: `FS_CORE_URL` is no longer read, pass `api_url=`. A client is a
  context manager (`with` and `async with` close it).
- Errors: `FartherShoreError` is the root of every SDK error, with
  `code: ErrorCode | None` and `status: int | None` from the table (no status
  override). `ConfigurationError` (`invalid_configuration`, a `ValueError`) is
  raised for an option the client cannot honour. `WebhookVerificationError`
  and `ReportError` now derive from `FartherShoreError`; `ReportError`'s
  platform fields are `platform_code`, `platform_message` and
  `platform_status`. A bootstrap failure answers with its table status
  (`jwks_unavailable` is 401).
- `Environments` is gone: use `EnvironmentSelector.production()`,
  `.preview(name)` and `.all_previews()`.
- One `require_principal(ctx, *, permission=None)`, returning a
  `CallerContext` whose `principal` and `signed_context` are not optional. The
  adapter-specific `require_principal` functions are removed; in FastAPI,
  `requires(permission)` is the dependency, and `Caller` is a `CallerContext`.
- Every adapter takes the client explicitly: `FartherShoreMiddleware(app,
client=fs)`, `FartherShore(app, client=fs)`, and Django's
  `FARTHERSHORE_CLIENT` setting is required.
- `WebhookEvent.type` is a `WebhookEventType`, or a plain string for a type
  newer than the SDK. `WebhookOutcome` names what happened to an accepted
  delivery.
- `farthershore_backend.testing`: `FakePlatform.client(**options)` takes
  `http_client=`.
- The `SECRET_KEY_ENV`, `WEBHOOK_PATH` and `DEFAULT_API_URL` constants are
  exported.

### Fixed

- A backend added while the process runs (for example a new preview deployment
  bound to the same origin) is served after one configuration refresh instead
  of being refused until the next periodic refresh. The backend id is checked
  only after the signature verifies, so a request with a bad signature never
  triggers a refresh, and the refresh is rate limited per backend id and shared
  with the environment and route checks.
- `FakePlatform.sign` takes `backend_id`, to sign for another backend.

## 0.1.0

First release.

- Request verification for backends behind the Farther Shore gateway, with
  middleware for ASGI and WSGI and integrations for FastAPI, Starlette, Flask
  and Django.
- The verified caller, permission checks, and usage reporting on response
  headers or after the response, including a meter for streamed responses.
- Platform webhooks on `POST /_fs/webhooks`.
- `farthershore_backend.testing`: a fake platform and request signer for your
  own tests.
