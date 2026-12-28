"""The Farther Shore backend SDK.

Farther Shore's gateway authenticates a business's customers, enforces their
plans, and forwards each request to the business's own backend with a
signature. This package runs in that backend. It verifies every request, says
who the caller is, reports what the request used, and tracks what happened
for analytics.

It is not the platform SDK, which manages a business through the Farther
Shore API. A minimal ASGI backend::

    from farthershore_backend import Client, Usage, require_principal
    from farthershore_backend.asgi import FartherShoreMiddleware, get_context

    fs = Client()  # reads FS_SECRET_KEY
    app = FartherShoreMiddleware(app, client=fs)

    async def create_widget(request):
        caller = require_principal(get_context(request), permission="widgets:write")
        caller.report(Usage(meter="widgets", values={"created": 1}))
        ...

Framework integrations live in :mod:`farthershore_backend.asgi`,
:mod:`farthershore_backend.wsgi`, :mod:`farthershore_backend.fastapi`,
:mod:`farthershore_backend.flask` and :mod:`farthershore_backend.django`.
Test helpers live in :mod:`farthershore_backend.testing`.
"""

from ._background_usage import BackgroundUsageResult, Balance
from ._claims import Principal, SignedContext, Subject, decode_context
from ._client import DEFAULT_API_URL, Client
from ._context import CallerContext, Context
from ._environments import EnvironmentSelector, preview, production
from ._errors import (
    ConfigurationError,
    FartherShoreError,
    ReportError,
    UsageError,
    WebhookVerificationError,
)
from ._http import HTTPClient, HTTPRequest, HTTPResponse
from ._nonce import AsyncNonceStore, MemoryNonceStore, NonceStore
from ._permissions import (
    READ_METHODS,
    credential_kind,
    has_permission,
    is_portal_session,
    permission_satisfies,
    require_member,
    require_permission,
    require_principal,
    require_service,
    route_permission,
)
from ._platform import Environment
from ._routes import ReconcileResult
from ._signing import PINNED_PLATFORM_ROOTS, PlatformRoot
from ._status import HealthReport, ReplayProtection
from ._stream_meter import StreamMeter
from ._usage import ReportResult, ResponseHeaders, Usage
from ._verify import IncomingRequest, SignatureProof
from ._version import __version__
from ._vocabulary import (
    SECRET_KEY_ENV,
    WEBHOOK_PATH,
    BackgroundUsageStopReason,
    CredentialKind,
    EnvironmentKind,
    ErrorCode,
    MemberVia,
    ReplayMode,
    SignatureRefusalReason,
    SubjectKind,
    Transport,
    WebhookClaimState,
    WebhookEventType,
    WebhookOutcome,
    WebhookVerificationReason,
    status_for_code,
)
from ._webhook_events import WebhookEvent
from ._webhook_signing import WebhookDelivery, verify_webhook
from ._webhook_store import WebhookClaim, WebhookRejection, WebhookResponse, WebhookStore
from ._wire import MAX_BODY_BYTES, body_hash_exempt

__all__ = [
    "DEFAULT_API_URL",
    "MAX_BODY_BYTES",
    "PINNED_PLATFORM_ROOTS",
    "READ_METHODS",
    "SECRET_KEY_ENV",
    "WEBHOOK_PATH",
    "AsyncNonceStore",
    "BackgroundUsageResult",
    "BackgroundUsageStopReason",
    "Balance",
    "CallerContext",
    "Client",
    "ConfigurationError",
    "Context",
    "CredentialKind",
    "Environment",
    "EnvironmentKind",
    "EnvironmentSelector",
    "ErrorCode",
    "FartherShoreError",
    "HTTPClient",
    "HTTPRequest",
    "HTTPResponse",
    "HealthReport",
    "IncomingRequest",
    "MemberVia",
    "MemoryNonceStore",
    "NonceStore",
    "PlatformRoot",
    "Principal",
    "ReconcileResult",
    "ReplayMode",
    "ReplayProtection",
    "ReportError",
    "ReportResult",
    "ResponseHeaders",
    "SignatureProof",
    "SignatureRefusalReason",
    "SignedContext",
    "StreamMeter",
    "Subject",
    "SubjectKind",
    "Transport",
    "Usage",
    "UsageError",
    "WebhookClaim",
    "WebhookClaimState",
    "WebhookDelivery",
    "WebhookEvent",
    "WebhookEventType",
    "WebhookOutcome",
    "WebhookRejection",
    "WebhookResponse",
    "WebhookStore",
    "WebhookVerificationError",
    "WebhookVerificationReason",
    "__version__",
    "body_hash_exempt",
    "credential_kind",
    "decode_context",
    "has_permission",
    "is_portal_session",
    "permission_satisfies",
    "preview",
    "production",
    "require_member",
    "require_permission",
    "require_principal",
    "require_service",
    "route_permission",
    "status_for_code",
    "verify_webhook",
]
