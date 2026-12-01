"""The Farther Shore backend SDK.

Farther Shore's gateway authenticates a business's customers, enforces their
plans, and forwards each request to the business's own backend with a
signature. This package runs in that backend. It verifies every request, says
who the caller is, and reports what the request used.

It is not the platform SDK, which manages a business through the Farther
Shore API. A minimal ASGI backend::

    from farthershore_backend import Client, Usage, require_principal
    from farthershore_backend.asgi import FartherShoreMiddleware, get_context

    fs = Client()  # reads FS_SECRET_KEY
    app = FartherShoreMiddleware(app, fs)

    async def create_widget(request):
        verified = require_principal(get_context(request), permission="widgets:write")
        verified.report(Usage("widgets", {"widgets": 1}))
        ...

Framework integrations live in :mod:`farthershore_backend.asgi`,
:mod:`farthershore_backend.wsgi`, :mod:`farthershore_backend.fastapi`,
:mod:`farthershore_backend.flask` and :mod:`farthershore_backend.django`.
Test helpers live in :mod:`farthershore_backend.testing`.
"""

from ._claims import Principal, SignedContext, Subject, SubjectKind, Via, decode_context
from ._client import Client
from ._context import Context
from ._environments import Environments, EnvironmentSelector
from ._errors import Code, FartherShoreError, ReportError, Transport, UsageError, status_for_code
from ._http import HTTPRequest, HTTPResponse
from ._nonce import AsyncNonceStore, MemoryNonceStore, NonceStore
from ._permissions import (
    READ_METHODS,
    CredentialKind,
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
from ._platform import Environment, EnvironmentKind
from ._routes import ReconcileResult
from ._status import HealthReport, ReplayMode, ReplayProtection
from ._usage import ReportResult, ResponseHeaders, StreamMeter, Usage
from ._verify import Request
from ._version import __version__
from ._webhooks import (
    EventType,
    WebhookClaim,
    WebhookClaimState,
    WebhookDelivery,
    WebhookEvent,
    WebhookResponse,
    WebhookStore,
    WebhookVerificationError,
    WebhookVerificationReason,
    verify_webhook,
)
from ._wire import MAX_BODY_BYTES, body_hash_exempt

__all__ = [
    "MAX_BODY_BYTES",
    "READ_METHODS",
    "AsyncNonceStore",
    "Client",
    "Code",
    "Context",
    "CredentialKind",
    "Environment",
    "EnvironmentKind",
    "EnvironmentSelector",
    "Environments",
    "EventType",
    "FartherShoreError",
    "HTTPRequest",
    "HTTPResponse",
    "HealthReport",
    "MemoryNonceStore",
    "NonceStore",
    "Principal",
    "ReconcileResult",
    "ReplayMode",
    "ReplayProtection",
    "ReportError",
    "ReportResult",
    "Request",
    "ResponseHeaders",
    "SignedContext",
    "StreamMeter",
    "Subject",
    "SubjectKind",
    "Transport",
    "Usage",
    "UsageError",
    "Via",
    "WebhookClaim",
    "WebhookClaimState",
    "WebhookDelivery",
    "WebhookEvent",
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
    "require_member",
    "require_permission",
    "require_principal",
    "require_service",
    "route_permission",
    "status_for_code",
    "verify_webhook",
]
