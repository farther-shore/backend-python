"""The internal wire names the SDK sends and reads, each spelled once.

Header names are lower case: HTTP header names are not case-sensitive, and
every adapter lower-cases what it receives.
"""

from __future__ import annotations

from typing import Final

# The headers the gateway signs a request with.
HEADER_PREFIX: Final = "x-fs-"
HEADER_SIGNATURE: Final = "x-fs-signature-v2"
HEADER_CERTIFICATE: Final = "x-fs-certificate"
HEADER_KEY_IDS: Final = "x-fs-key-ids"
HEADER_REQUEST_ID: Final = "x-fs-request-id"
HEADER_TIMESTAMP: Final = "x-fs-timestamp"
HEADER_BUSINESS_ID: Final = "x-fs-business-id"
HEADER_ENVIRONMENT_ID: Final = "x-fs-environment-id"
HEADER_ENVIRONMENT_EPOCH: Final = "x-fs-environment-epoch"
HEADER_BACKEND_ID: Final = "x-fs-backend-id"
HEADER_ROUTE_ID: Final = "x-fs-route-id"
HEADER_POLICY_VERSION: Final = "x-fs-policy-version"
HEADER_BODY_HASH: Final = "x-fs-body-hash"
HEADER_CONTEXT: Final = "x-fs-context"
HEADER_REPORT_URL: Final = "x-fs-report-url"

# The headers usage rides a response on.
HEADER_METERING: Final = "x-fs-metering"
HEADER_METERING_SIGNATURE: Final = "x-fs-metering-sig"
HEADER_METERING_TOKEN: Final = "x-fs-metering-token"

# The headers of a platform webhook delivery. It carries a certificate and key
# ids under the same names as a request.
HEADER_WEBHOOK_ID: Final = "x-fs-webhook-id"
HEADER_WEBHOOK_TIMESTAMP: Final = "x-fs-webhook-timestamp"
HEADER_WEBHOOK_SIGNATURE: Final = "x-fs-webhook-signature"
HEADER_WEBHOOK_EVENT: Final = "x-fs-webhook-event"

# Standard headers, spelled as the SDK sends them.
HEADER_AUTHORIZATION: Final = "Authorization"
HEADER_CONTENT_TYPE: Final = "Content-Type"
HEADER_CONTENT_LENGTH: Final = "Content-Length"
HEADER_ACCEPT: Final = "Accept"
HEADER_ALLOW: Final = "Allow"
# Standard headers, spelled as the SDK reads them from a lower-cased map.
LOWER_AUTHORIZATION: Final = HEADER_AUTHORIZATION.lower()
LOWER_CONTENT_TYPE: Final = HEADER_CONTENT_TYPE.lower()
LOWER_CONTENT_LENGTH: Final = HEADER_CONTENT_LENGTH.lower()
LOWER_RETRY_AFTER: Final = "retry-after"

BEARER: Final = "Bearer "
JSON: Final = "application/json"
JSON_UTF8: Final = "application/json; charset=utf-8"
METHOD_GET: Final = "GET"
METHOD_HEAD: Final = "HEAD"
METHOD_POST: Final = "POST"
METHOD_OPTIONS: Final = "OPTIONS"

# Keys of the JSON bodies the SDK answers with.
FIELD_ERROR: Final = "error"
FIELD_OK: Final = "ok"
FIELD_KIND: Final = "kind"
FIELD_ID: Final = "id"
FIELD_REASON: Final = "reason"

LOGGER: Final = "farthershore_backend"
"""The name of the logger the SDK writes to."""

CONTEXT_KEY: Final = "farthershore"
"""The name a verified context is stored under in request-scoped state."""
