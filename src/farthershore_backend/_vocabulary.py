"""The fixed words every Farther Shore backend SDK shares.

Every error code, typed value, the one environment variable and the webhook
path are spelled here and nowhere else in the package. A test compares this
module with the shared ``vocabulary.json``.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from ._values import Value

SECRET_KEY_ENV: Final = "FS_SECRET_KEY"
"""The one environment variable the SDK reads, and only when no key is passed in code."""

WEBHOOK_PATH: Final = "/_fs/webhooks"
"""The path the middleware answers platform webhooks on."""


class ErrorCode(Value):
    """A stable reason for an error, the same in every Farther Shore backend SDK.

    :func:`status_for_code` gives the HTTP status each code is answered with.
    """

    # A request refused before or by the handler.
    MISSING_SIGNATURE = "missing_signature"
    MALFORMED_SIGNATURE = "malformed_signature"
    UNKNOWN_KEY_ID = "unknown_key_id"
    JWKS_UNAVAILABLE = "jwks_unavailable"
    BAD_SIGNATURE = "bad_signature"
    BODY_HASH_MISMATCH = "body_hash_mismatch"
    ROUTE_MISMATCH = "route_mismatch"
    CLOCK_SKEW = "clock_skew"
    EXPIRED_SIGNATURE = "expired_signature"
    REPLAYED_NONCE = "replayed_nonce"
    BODY_TOO_LARGE = "body_too_large"
    ENVIRONMENT_MISMATCH = "environment_mismatch"
    ENVIRONMENT_UNKNOWN = "environment_unknown"
    MISSING_TOKEN = "missing_token"
    INVALID_TOKEN = "invalid_token"
    CONTEXT_UNVERIFIED = "context_unverified"
    PRINCIPAL_REQUIRED = "principal_required"
    MEMBER_SUBJECT_REQUIRED = "member_subject_required"
    SERVICE_SUBJECT_REQUIRED = "service_subject_required"
    SURFACE_NOT_ALLOWED = "surface_not_allowed"
    ROUTE_UNKNOWN = "route_unknown"
    PERMISSION_DENIED = "permission_denied"
    INVALID_JSON = "invalid_json"
    INTERNAL_ERROR = "internal_error"
    # A platform webhook delivery answered on the webhook path.
    WEBHOOK_SECRETS_UNAVAILABLE = "webhook_secrets_unavailable"
    WEBHOOK_SECRET_MISSING = "webhook_secret_missing"
    METHOD_NOT_ALLOWED = "method_not_allowed"
    PAYLOAD_TOO_LARGE = "payload_too_large"
    RAW_BODY_UNAVAILABLE = "raw_body_unavailable"
    INVALID_ENVELOPE = "invalid_envelope"
    BUSINESS_MISMATCH = "business_mismatch"
    STORE_UNAVAILABLE = "store_unavailable"
    IN_FLIGHT = "in_flight"
    HANDLER_ERROR = "handler_error"
    # Malformed usage, raised to the handler. Never an HTTP answer.
    INVALID_METER_KEY = "invalid_meter_key"
    INVALID_METER_VALUE = "invalid_meter_value"
    INVALID_UNITS_CONSUMED = "invalid_units_consumed"
    INVALID_BACKGROUND_USAGE = "invalid_background_usage"
    # A client option that cannot be honoured. Never an HTTP answer.
    INVALID_CONFIGURATION = "invalid_configuration"


_STATUS: Final[Mapping[ErrorCode, int | None]] = MappingProxyType(
    {
        ErrorCode.MISSING_SIGNATURE: 401,
        ErrorCode.MALFORMED_SIGNATURE: 401,
        ErrorCode.UNKNOWN_KEY_ID: 401,
        ErrorCode.JWKS_UNAVAILABLE: 401,
        ErrorCode.BAD_SIGNATURE: 401,
        ErrorCode.BODY_HASH_MISMATCH: 401,
        ErrorCode.ROUTE_MISMATCH: 401,
        ErrorCode.CLOCK_SKEW: 401,
        ErrorCode.EXPIRED_SIGNATURE: 401,
        ErrorCode.REPLAYED_NONCE: 401,
        ErrorCode.BODY_TOO_LARGE: 413,
        ErrorCode.ENVIRONMENT_MISMATCH: 401,
        ErrorCode.ENVIRONMENT_UNKNOWN: 401,
        ErrorCode.MISSING_TOKEN: 401,
        ErrorCode.INVALID_TOKEN: 401,
        ErrorCode.CONTEXT_UNVERIFIED: 401,
        ErrorCode.PRINCIPAL_REQUIRED: 401,
        ErrorCode.MEMBER_SUBJECT_REQUIRED: 403,
        ErrorCode.SERVICE_SUBJECT_REQUIRED: 403,
        ErrorCode.SURFACE_NOT_ALLOWED: 403,
        ErrorCode.ROUTE_UNKNOWN: 403,
        ErrorCode.PERMISSION_DENIED: 403,
        ErrorCode.INVALID_JSON: 400,
        ErrorCode.INTERNAL_ERROR: 500,
        ErrorCode.WEBHOOK_SECRETS_UNAVAILABLE: 503,
        ErrorCode.WEBHOOK_SECRET_MISSING: 503,
        ErrorCode.METHOD_NOT_ALLOWED: 405,
        ErrorCode.PAYLOAD_TOO_LARGE: 413,
        ErrorCode.RAW_BODY_UNAVAILABLE: 400,
        ErrorCode.INVALID_ENVELOPE: 400,
        ErrorCode.BUSINESS_MISMATCH: 401,
        ErrorCode.STORE_UNAVAILABLE: 503,
        ErrorCode.IN_FLIGHT: 503,
        ErrorCode.HANDLER_ERROR: 500,
        ErrorCode.INVALID_METER_KEY: None,
        ErrorCode.INVALID_METER_VALUE: None,
        ErrorCode.INVALID_UNITS_CONSUMED: None,
        ErrorCode.INVALID_BACKGROUND_USAGE: None,
        ErrorCode.INVALID_CONFIGURATION: None,
    }
)


def status_for_code(code: ErrorCode) -> int | None:
    """Return the HTTP status an error code is answered with.

    ``None`` for the usage and configuration codes, which are raised to your
    code and never answered.
    """
    return _STATUS[code]


class SignatureRefusalReason(Value):
    """The precise reason a signed request was refused.

    It is sent as ``reason`` beside the error code, and only where it says
    more than the code does.
    """

    CERTIFICATE_INVALID = "certificate_invalid"
    """The platform certificate is malformed, forged or for another use."""
    UNKNOWN_PLATFORM_ROOT = "unknown_platform_root"
    """The certificate is under a root this release does not trust. Upgrade the SDK."""
    CERTIFICATE_EXPIRED = "certificate_expired"
    """The certificate is outside its validity. Check the machine's clock."""
    KEY_NOT_AUTHORIZED = "key_not_authorized"
    """The request was signed for a different secret key than this backend's."""


class Transport(Value):
    """How a usage report reached the platform."""

    RESPONSE_HEADERS = "in_band"
    """It rode the response as signed headers, with no extra network call."""
    POST_STREAM = "post_stream"
    """It was delivered with a separate call after the response had started."""


class BackgroundUsageStopReason(Value):
    """Why a customer's background work should stop."""

    BALANCE_EXHAUSTED = "balance_exhausted"
    """Their balance is used up."""
    LIMIT_REACHED = "limit_reached"
    """They reached a limit."""
    CUSTOMER_INACTIVE = "customer_inactive"
    """Their subscription no longer serves them."""


class SubjectKind(Value):
    """Whether the caller is a member (a person) or a service account."""

    MEMBER = "member"
    """A person in the customer's organization."""
    SERVICE = "service"
    """An organization-owned service account."""


class MemberVia(Value):
    """How a member authenticated."""

    SESSION = "session"
    """Signed in to the portal."""
    API_KEY = "api_key"
    """With a personal API key."""


class CredentialKind(Value):
    """The credential a request was made with."""

    PORTAL_SESSION = "portal_session"
    """A member signed in to the portal."""
    API_KEY = "api_key"
    """A member's personal key, or any service account key."""


class EnvironmentKind(Value):
    """Whether an environment is production or a preview."""

    PRODUCTION = "production"
    PREVIEW = "preview"


class ReplayMode(Value):
    """How far replay protection reaches."""

    SINGLE_INSTANCE = "single-instance"
    """The default in-memory store, which covers this process only."""
    SHARED = "shared"
    """A store you passed, shared by every process that uses it."""


class WebhookClaimState(Value):
    """What a :class:`WebhookStore` knows about a delivery id."""

    FRESH = "fresh"
    """Unseen: the caller now holds its lease and runs the handler."""
    IN_FLIGHT = "in_flight"
    """Another delivery of the same id is still being handled."""
    PROCESSED = "processed"
    """Already handled."""
    SATURATED = "saturated"
    """The store cannot keep the id: run the handler without a lease."""


class WebhookVerificationReason(Value):
    """Why a webhook signature was not accepted."""

    MISSING_HEADERS = "missing_headers"
    INVALID_TIMESTAMP = "invalid_timestamp"
    TIMESTAMP_OUT_OF_TOLERANCE = "timestamp_out_of_tolerance"
    NO_MATCHING_SIGNATURE = "no_matching_signature"


class WebhookOutcome(Value):
    """What happened to a webhook delivery that was accepted with 200."""

    HANDLED = "handled"
    """A handler was registered for its type and ran."""
    IGNORED = "ignored"
    """Its type is known, and no handler is registered for it."""
    UNKNOWN_TYPE = "unknown_type"
    """Its type is newer than this SDK."""
    DUPLICATE = "duplicate"
    """The webhook store had already seen its id."""


class WebhookEventType(Value):
    """The platform events a backend can receive."""

    SUBSCRIPTION_CREATED = "subscription.created"
    SUBSCRIPTION_UPDATED = "subscription.updated"
    SUBSCRIPTION_CANCELED = "subscription.canceled"
    PAYMENT_SUCCEEDED = "payment.succeeded"
    PAYMENT_FAILED = "payment.failed"
    ENTITLEMENT_CHANGED = "entitlement.changed"
    USAGE_THRESHOLD_REACHED = "usage.threshold_reached"
    BALANCE_LOW = "balance.low"
    BALANCE_EXHAUSTED = "balance.exhausted"
    CUSTOMER_CREATED = "customer.created"
    CUSTOMER_DELETED = "customer.deleted"
    CUSTOMER_MEMBER_ADDED = "customer.member.added"
    CUSTOMER_MEMBER_UPDATED = "customer.member.updated"
    CUSTOMER_MEMBER_REMOVED = "customer.member.removed"
    WEBHOOK_TEST = "webhook.test"
    """Sent when a test delivery is requested."""


class ProductEventErrorCode(Value):
    """A product analytics validation or delivery failure."""

    INVALID_EVENT_ID = "invalid_event_id"
    INVALID_EVENT_NAME = "invalid_event_name"
    INVALID_EVENT_PROPERTY = "invalid_event_property"
    INVALID_EVENT_TIME = "invalid_event_time"
    TOO_MANY_EVENTS = "too_many_events"
    EVENTS_TOO_LARGE = "events_too_large"
    MISSING_CUSTOMER = "missing_customer"
    INVALID_SIGNATURE = "invalid_signature"
    INVALID_BATCH = "invalid_batch"


PRODUCT_EVENTS_VERSION = 1
PRODUCT_EVENT_ID_DOMAIN = "farthershore:product-event-id:v1\n"
PRODUCT_EVENTS_SIGNING_DOMAIN = "farthershore:product-events:v1\n"
USAGE_SIGNING_INFO = b"fs-usage-signing-v1"
PRODUCT_EVENT_BASE32 = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
PRODUCT_EVENTS_PATH = "/v1/events"
PRODUCT_EVENTS_METHOD = "POST"
PRODUCT_EVENTS_KEY_ID = "x-fs-events-key-id"
PRODUCT_EVENTS_SIGNATURE = "x-fs-events-signature"
PRODUCT_EVENTS_CONTENT_TYPE = "content-type"
PRODUCT_EVENTS_JSON = "application/json"
# The keys of the body an event is sent in.
EVENTS: Final = "events"
EVENTS_VERSION: Final = "eventsVersion"
SUBSCRIBER_ID: Final = "subscriberId"
# What one tracked event stores, as event-properties.json has it.
MAX_EVENT_PROPERTIES: Final = 8
# ECMAScript String.trim whitespace, matching the wire contract's key/customer rules.
PRODUCT_EVENT_WHITESPACE = (
    "\u0009\u000a\u000b\u000c\u000d\u0020\u00a0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000\ufeff"
)


class ProductCostErrorCode(Value):
    """A product cost validation or delivery failure."""

    INVALID_COST_ID = "invalid_event_id"
    INVALID_COST_CATEGORY = "invalid_cost_category"
    INVALID_COST_QUANTITY = "invalid_cost_quantity"
    INVALID_COST_AMOUNT = "invalid_cost_amount"
    INVALID_COST_CURRENCY = "invalid_cost_currency"
    INVALID_COST_TIME = "invalid_event_time"
    TOO_MANY_COSTS = "too_many_costs"
    COSTS_TOO_LARGE = "costs_too_large"
    MISSING_CUSTOMER = "missing_customer"
    INVALID_SIGNATURE = "invalid_signature"
    INVALID_BATCH = "invalid_batch"


PRODUCT_COSTS_VERSION: Final = 1
PRODUCT_COST_ID_DOMAIN: Final = "farthershore:product-cost-id:v1\n"
COSTS: Final = "costs"
COSTS_VERSION: Final = "costsVersion"
CATEGORY: Final = "category"
PROVIDER: Final = "provider"
MODEL: Final = "model"
QUANTITIES: Final = "quantities"
AMOUNT: Final = "amount"
CURRENCY: Final = "currency"
REQUEST_ID: Final = "requestId"
REQUEST_ID_INPUT: Final = "request_id"
ID: Final = "id"
CUSTOMER: Final = "customer"
AT: Final = "at"
DEDUPE_KEY: Final = "dedupe_key"
COST_PRICING_REPORTED: Final = "reported"
COST_PRICING_QUANTITIES_PREFIX: Final = "quantities:"
ACCEPTED: Final = "accepted"
REJECTED: Final = "rejected"
INDEX: Final = "index"
CODE: Final = "code"
MESSAGE: Final = "message"

# Product analytics validation limits, pinned to the shared vocabulary.
PRODUCT_EVENT_REPORT_COUNT = 20
PRODUCT_EVENT_BATCH_COUNT = 500
PRODUCT_EVENT_BATCH_BYTES = 262144
PRODUCT_EVENT_NAME_CHARS = 64
PRODUCT_EVENT_PROPERTY_KEY_CHARS = 128
PRODUCT_EVENT_PROPERTY_STRING_CHARS = 256
PRODUCT_EVENT_PROPERTIES_BYTES = 2048
PRODUCT_COST_IN_BAND_COUNT = 20
PRODUCT_COST_IN_BAND_BYTES = 4096
PRODUCT_COST_BATCH_COUNT = 500
PRODUCT_COST_BATCH_BYTES = 262144
PRODUCT_COST_CATEGORY_CHARS = 64
PRODUCT_COST_PROVIDER_CHARS = 128
PRODUCT_COST_MODEL_CHARS = 128
PRODUCT_COST_QUANTITY_KEY_CHARS = 64
PRODUCT_COST_QUANTITY_COUNT = 4
PRODUCT_COST_REQUEST_ID_CHARS = 128
