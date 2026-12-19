# Changelog

## [Unreleased]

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
