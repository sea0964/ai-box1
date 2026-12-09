import hmac
import urllib.request
from datetime import datetime, timezone
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import (
    Cookie,
    Depends,
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    UploadFile,
    status,
)
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.answer_runtime_binding import DifyAnswerWorkflowProvider
from app.auth import ExternalIdentity, authenticate_external_identity
from app.background_jobs import (
    BackgroundJobDispatcher,
    GoogleDriveSyncJobPayload,
    NasSmbSyncJobPayload,
)
from app.config import get_settings
from app.reminder_service import ReminderCreate, ReminderService
from app.schemas import ReminderCreateRequest, ReminderEnabledRequest, ReminderResponse, ReminderRunResponse
from app.context_services import (
    BOOTSTRAP_REQUIRED_DETAIL,  # noqa: F401 - compatibility re-export
    UNLINKED_IDENTITY_DETAIL,  # noqa: F401 - compatibility re-export
    AIBoxIdentityContext,
    DeploymentContextService,
    IdentityContextService,
)
from app.compliance_service import (
    ComplianceAuditService,
    ComplianceContextUnavailable,
    ComplianceService,
    ModelCapabilityUnavailable,
)
from app.compliance_policy import CURRENT_TW_GOV_EVIDENCE_POLICY_VERSION
from app.customer_data_export_service import CustomerDataExportService
from app.conversation_persistence import (
    ConversationPersistenceError,
    ConversationPersistenceErrorCode,
    ConversationPersistenceService,
    PersistedCitation,
    PersistedMessage,
)
from app.conversation_query_service import (
    AnswerWorkflowProvider,
    ConversationQueryError,
    ConversationQueryErrorCode,
    ConversationQueryRequest,
    ConversationQueryService,
)
from app.db import get_db, get_engine, get_session_factory
from app.document_status_service import (
    DocumentStatusService,
    DocumentStatusUnavailable,
    DocumentVersionAccessDenied,
    DocumentVersionNotFound,
)
from app.google_drive_source_configuration_service import (
    GoogleDriveSourceConfigurationError,
    GoogleDriveSourceConfigurationService,
)
from app.google_drive_oauth_service import (
    GOOGLE_DRIVE_OAUTH_CALLBACK_PATH,
    GOOGLE_DRIVE_OAUTH_COOKIE,
    GoogleAuthOAuthlibProvider,
    GoogleDriveOAuthError,
    GoogleDriveOAuthService,
    SecretStoreGoogleDriveOAuthFlowStore,
)
from app.nas_smb_source_configuration_service import (
    NasSmbSourceConfigurationError,
    NasSmbSourceConfigurationService,
)
from app.nas_smb_source_acl_policy_service import (
    NasSmbSourceAclPolicyError, NasSmbSourceAclPolicyService,
)
from app.export_artifact import (
    ArtifactGenerationError,
    ReleaseIdentityUnavailable,
    record_artifact_outcome,
    record_generated_artifact,
)
from app.line_webhook_adapter import (
    LineWebhookAdapter,
    LineWebhookAdapterError,
    LineWebhookErrorCode,
    parse_line_signature_headers,
    read_bounded_line_webhook_body,
)
from app.line_message_service import LineMessageService
from app.line_messaging_adapter import LineMessagingAdapter
from app.line_channel_configuration_service import (
    LineChannelConfigurationError,
    LineChannelConfigurationRequest,
    LineChannelConfigurationResponse,
    LineChannelConfigurationService,
)
from app.line_account_link_api import LineAccountLinkASGIMiddleware
from app.line_account_link_runtime import LineAccountLinkRuntime
from app.line_account_link_service import (
    LineAccountLinkError,
    LineAccountLinkErrorCode,
    LineAccountLinkService,
)
from app.manual_upload_cleanup_service import (
    DocumentCleanupNotFound,
    DocumentCleanupReauthenticationRequired,
    DocumentCleanupUnavailable,
    DocumentRetentionActive,
    ManualUploadCleanupService,
)
from app.manual_upload_service import (
    DocumentVersionUpdateInProgress,
    ManualUploadDocumentNotFound,
    KnowledgeBaseNotFound,
    KnowledgeProcessingUnavailable,
    ManualUploadService,
    UploadCommitFailed,
)
from app.models import Deployment
from app.models import Event
from app.models import KnowledgeBase
from app.model_provider_configuration_service import (
    ModelProviderConfigurationError,
    ModelProviderConfigurationService,
)
from app.restore_test_evidence_service import (
    RestoreTestEvidenceError,
    RestoreTestEvidenceService,
)
from app.original_file_store import (
    OriginalAlreadyExists,
    OriginalFileStore,
    OriginalStorageUnavailable,
    OriginalTooLarge,
    get_original_file_store,
)
from app.pgqueuer_runtime import PgQueuerBackgroundJobDispatcher
from app.schemas import (
    ConversationCitationResponse,
    ConversationMessageResponse,
    ConversationMessagesResponse,
    ConversationQueryResponse,
    ComplianceStatusResponse,
    CurrentKnowledgeBaseResponse,
    CurrentTenantResponse,
    CurrentUserResponse,
    DocumentCleanupResponse,
    DocumentVersionStatusResponse,
    ManualUploadResponse,
    LineAccountLinkBootstrapResponse,
    LineAccountLinkCapabilityResponse,
    LineAccountLinkInspectResponse,
    LineIdentityLinkStatusResponse,
    LineAccountLinkPublicErrorResponse,
    TenantBootstrapRequest,
    TenantBootstrapResponse,
    TenantAdminEnrollmentClaimRequest,
    TenantAdminEnrollmentClaimResponse,
    VersionResponse,
    RestoreTestEvidenceResponse,
    ModelProviderConfigurationRequest,
    ModelProviderConfigurationResponse,
    ModelProviderOperationResponse,
    GoogleDriveSourceConfigurationRequest,
    GoogleDriveSourceConfigurationResponse,
    GoogleDriveOAuthStartRequest,
    GoogleDriveOAuthStartResponse,
    GoogleDriveSourceReauthorizationRequest,
    GoogleDriveSyncOperationResponse,
    NasSmbSourceConfigurationRequest,
    NasSmbSourceConfigurationResponse,
    NasSmbSyncOperationResponse,
    NasSmbAclDraftRequest, NasSmbAclActivateRequest,
    NasSmbAclVersionRequest, NasSmbAclPolicyResponse,
)
from app.secret_store import (
    EnvironmentMasterKeyProvider,
    LocalEncryptedSecretStore,
    SecretStore,
)
from app.tenant_admin_enrollment_service import (
    TenantAdminEnrollmentError,
    TenantAdminEnrollmentService,
)
from app.secure_retrieval_service import (
    DifyRetrievalAdapterProvider,
    RetrievalAdapterProvider,
)
from app.upload_validation import UploadValidationError
from app.usage_evidence_service import UsageEvidenceService
from app.security_event_view_service import SecurityEventView, SecurityEventViewService

_line_account_link_runtime: LineAccountLinkRuntime | None = None


def get_line_account_link_handler():
    runtime = _line_account_link_runtime
    if runtime is None:
        raise RuntimeError("LINE account-link runtime is not initialized")
    return runtime.handler


async def start_line_account_link_runtime() -> None:
    global _line_account_link_runtime
    if _line_account_link_runtime is not None:
        return
    runtime = await run_in_threadpool(
        LineAccountLinkRuntime.build,
        settings=get_settings(),
    )
    _line_account_link_runtime = runtime


async def stop_line_account_link_runtime() -> None:
    global _line_account_link_runtime
    runtime = _line_account_link_runtime
    _line_account_link_runtime = None
    if runtime is not None:
        await runtime.aclose()


app = FastAPI(title="AI Box Gateway", version="0.1.0")


@app.exception_handler(RequestValidationError)
async def redact_model_provider_validation_error(
    request: Request,
    exc: RequestValidationError,
) -> JSONResponse:
    if (
        (
            request.method == "PUT"
            and request.url.path
            in {"/api/v1/admin/model-provider", "/api/v1/admin/line-channel"}
        )
        or (
            request.method == "POST"
            and request.url.path
            in {
                "/api/v1/admin/knowledge-sources/google-drive",
                "/api/v1/knowledge-sources/google-drive/oauth/start",
                "/api/v1/knowledge-sources/google-drive/oauth/finalize",
                "/api/v1/admin/knowledge-sources/nas-smb",
                "/api/v1/identity/tenant-admin-enrollment/claim",
            }
        )
        or (
            request.method == "GET"
            and request.url.path
            == "/api/v1/integrations/google-drive/oauth/callback"
        )
    ):
        safe_errors = [
            {
                key: value
                for key, value in error.items()
                if key not in {"input", "ctx"}
            }
            for error in exc.errors()
        ]
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={"detail": jsonable_encoder(safe_errors)},
        )
    return await request_validation_exception_handler(request, exc)
app.router.add_event_handler("startup", start_line_account_link_runtime)
app.router.add_event_handler("shutdown", stop_line_account_link_runtime)
app.add_middleware(
    LineAccountLinkASGIMiddleware,
    handler_provider=get_line_account_link_handler,
    public_origin=get_settings().ai_box_public_origin,
)


async def line_account_link_contract_fallback(request: Request) -> JSONResponse:
    """Sanitized fallback; the raw-ASGI middleware owns every live request."""

    del request
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={
            "detail": {
                "code": "TEMPORARILY_UNAVAILABLE",
                "message": "LINE 帳號連結服務暫時無法使用，請稍後重新開始。",
            }
        },
        headers={
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
            "Referrer-Policy": "no-referrer",
        },
    )


_LINE_ACCOUNT_LINK_ERROR_RESPONSES = {
    code: {"model": LineAccountLinkPublicErrorResponse}
    for code in (400, 401, 403, 404, 408, 409, 413, 429, 431, 503)
}
_LINE_ACCOUNT_LINK_BOOTSTRAP_BODY = {
    "requestBody": {
        "required": True,
        "content": {
            "application/json": {
                "schema": {
                    "title": "LineAccountLinkBootstrapRequest",
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["handoff"],
                    "properties": {
                        "handoff": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 2048,
                            "pattern": (
                                r"^lalh[12]\.[A-Za-z0-9_-]{1,32}\."
                                r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+(?![\s\S])"
                            ),
                        }
                    },
                }
            }
        },
    }
}


def _line_account_link_header_parameter(
    name: str,
    *,
    schema: dict[str, object],
    description: str,
    required: bool = True,
) -> dict[str, object]:
    return {
        "name": name,
        "in": "header",
        "required": required,
        "description": description,
        "schema": schema,
    }


def _line_account_link_request_parameters(
    *,
    authenticated: bool = False,
    origin: bool = False,
    flow: bool = False,
    confirm: bool = False,
    navigation: bool = False,
    cookie: bool = False,
    cookie_required: bool = True,
) -> list[dict[str, object]]:
    parameters: list[dict[str, object]] = []
    if authenticated:
        parameters.append(
            _line_account_link_header_parameter(
                "Authorization",
                schema={"type": "string", "minLength": 8, "maxLength": 8192},
                description="Exactly one Bearer JWT header.",
            )
        )
    if origin:
        parameters.append(
            _line_account_link_header_parameter(
                "Origin",
                schema={"type": "string", "enum": [get_settings().ai_box_public_origin]},
                description="Exact configured AI Box public origin.",
            )
        )
    if flow:
        parameters.append(
            _line_account_link_header_parameter(
                "X-AIBox-Link-Flow",
                schema={
                    "type": "string",
                    "minLength": 22,
                    "maxLength": 22,
                    "pattern": r"^[A-Za-z0-9_-]{22}$",
                },
                description="Non-sensitive per-tab flow identifier.",
            )
        )
    if confirm:
        parameters.append(
            _line_account_link_header_parameter(
                "X-AIBox-Link-Confirm",
                schema={"type": "string", "enum": ["1"]},
                description="Fixed explicit-confirmation marker.",
            )
        )
    parameters.extend(
        (
            _line_account_link_header_parameter(
                "Sec-Fetch-Site",
                schema={"type": "string", "enum": ["same-origin"]},
                description="Required same-origin Fetch Metadata.",
            ),
            _line_account_link_header_parameter(
                "Sec-Fetch-Mode",
                schema={"type": "string", "enum": ["navigate" if navigation else "cors"]},
                description="Required Fetch Metadata mode.",
            ),
            _line_account_link_header_parameter(
                "Sec-Fetch-Dest",
                schema={"type": "string", "enum": ["document" if navigation else "empty"]},
                description="Required Fetch Metadata destination.",
            ),
        )
    )
    if cookie:
        parameters.append(
            _line_account_link_header_parameter(
                "Cookie",
                schema={"type": "string", "minLength": 1, "maxLength": 8192},
                description=(
                    "Exactly one matching flow-scoped HttpOnly LINE account-link cookie; "
                    "the raw value is never returned."
                ),
                required=cookie_required,
            )
        )
    return parameters


_LINE_ACCOUNT_LINK_BOOTSTRAP_OPENAPI = {
    **_LINE_ACCOUNT_LINK_BOOTSTRAP_BODY,
    "parameters": _line_account_link_request_parameters(origin=True),
}
_LINE_ACCOUNT_LINK_INSPECT_OPENAPI = {
    "parameters": _line_account_link_request_parameters(
        authenticated=True,
        flow=True,
        cookie=True,
    )
}
_LINE_ACCOUNT_LINK_CANCEL_OPENAPI = {
    "parameters": _line_account_link_request_parameters(
        origin=True,
        flow=True,
        cookie=True,
        cookie_required=False,
    )
}
_LINE_ACCOUNT_LINK_CONFIRM_OPENAPI = {
    "parameters": _line_account_link_request_parameters(
        authenticated=True,
        origin=True,
        flow=True,
        confirm=True,
        cookie=True,
    )
}
_LINE_ACCOUNT_LINK_REDIRECT_OPENAPI = {
    "parameters": _line_account_link_request_parameters(
        origin=True,
        navigation=True,
        cookie=True,
        cookie_required=False,
    ),
    "requestBody": {
        "required": True,
        "description": (
            "Two order-independent form fields are required exactly once: "
            "intent=redirect and a canonical 22-character flow_id."
        ),
        "content": {
            "application/x-www-form-urlencoded": {
                "schema": {
                    "title": "LineAccountLinkRedirectRequest",
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["intent", "flow_id"],
                    "properties": {
                        "intent": {"type": "string", "enum": ["redirect"]},
                        "flow_id": {
                            "type": "string",
                            "minLength": 22,
                            "maxLength": 22,
                            "pattern": r"^[A-Za-z0-9_-]{22}$",
                        },
                    },
                }
            }
        },
    },
}

app.add_api_route(
    "/api/v1/capabilities/line-account-link",
    line_account_link_contract_fallback,
    methods=["GET"],
    operation_id="get_line_account_link_handoff_capability",
    response_model=LineAccountLinkCapabilityResponse,
    responses={
        400: {"model": LineAccountLinkPublicErrorResponse},
        503: {"model": LineAccountLinkCapabilityResponse},
    },
    tags=["LINE account link"],
)
app.add_api_route(
    "/api/v1/integrations/line/account-links/handoff",
    line_account_link_contract_fallback,
    methods=["POST"],
    operation_id="bootstrap_line_account_link_handoff",
    response_model=LineAccountLinkBootstrapResponse,
    responses=_LINE_ACCOUNT_LINK_ERROR_RESPONSES,
    openapi_extra=_LINE_ACCOUNT_LINK_BOOTSTRAP_OPENAPI,
    tags=["LINE account link"],
)
app.add_api_route(
    "/api/v1/integrations/line/account-links/handoff",
    line_account_link_contract_fallback,
    methods=["GET"],
    operation_id="inspect_line_account_link_handoff",
    response_model=LineAccountLinkInspectResponse,
    responses=_LINE_ACCOUNT_LINK_ERROR_RESPONSES,
    openapi_extra=_LINE_ACCOUNT_LINK_INSPECT_OPENAPI,
    tags=["LINE account link"],
)
app.add_api_route(
    "/api/v1/integrations/line/account-links/handoff",
    line_account_link_contract_fallback,
    methods=["DELETE"],
    operation_id="cancel_line_account_link_handoff",
    status_code=204,
    responses=_LINE_ACCOUNT_LINK_ERROR_RESPONSES,
    openapi_extra=_LINE_ACCOUNT_LINK_CANCEL_OPENAPI,
    tags=["LINE account link"],
)
app.add_api_route(
    "/api/v1/integrations/line/account-links/confirm",
    line_account_link_contract_fallback,
    methods=["POST"],
    operation_id="confirm_line_account_link_handoff",
    status_code=204,
    responses=_LINE_ACCOUNT_LINK_ERROR_RESPONSES,
    openapi_extra=_LINE_ACCOUNT_LINK_CONFIRM_OPENAPI,
    tags=["LINE account link"],
)
app.add_api_route(
    "/api/v1/integrations/line/account-links/redirect",
    line_account_link_contract_fallback,
    methods=["POST"],
    operation_id="redirect_line_account_link_handoff",
    status_code=303,
    responses={
        303: {
            "description": "Fixed LINE provider or same-origin restart redirect",
            "headers": {"Location": {"schema": {"type": "string"}}},
        }
    },
    openapi_extra=_LINE_ACCOUNT_LINK_REDIRECT_OPENAPI,
    tags=["LINE account link"],
)

UPLOAD_ERROR_MESSAGES = {
    "knowledge_base_not_found": "找不到可用的知識庫。",
    "document_not_found": "找不到可更新的文件。",
    "document_version_update_in_progress": "文件已有更新版本正在處理中。",
    "knowledge_processing_unavailable": "知識處理服務暫時無法使用，請稍後再試。",
    "invalid_filename": "檔案名稱無效，請重新命名後再上傳。",
    "unsupported_file_type": "目前僅支援 PDF、DOCX、XLSX 與 PPTX 檔案。",
    "file_type_mismatch": "檔案內容與副檔名不一致。",
    "invalid_file_container": "檔案內容不完整或格式無效。",
    "original_already_exists": "原始檔案已存在，請重新上傳。",
    "file_too_large": "檔案超過允許的大小。",
    "original_storage_unavailable": "原始檔案儲存服務暫時無法使用。",
    "upload_commit_failed": "上傳交易失敗，請稍後再試。",
}


def probe_database() -> bool:
    try:
        with get_engine().connect() as connection:
            connection.execute(text("SELECT 1"))
        return True
    except Exception:  # noqa: BLE001 - health probe must fail closed
        return False


def probe_http(url: str, timeout: float = 2) -> bool:
    try:
        request = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return 200 <= response.status < 400
    except Exception:  # noqa: BLE001 - health probe must fail closed
        return False


def probe_keycloak() -> bool:
    return probe_http(get_settings().keycloak_jwks_url)


def probe_dify() -> bool:
    # Dify's pinned runtime defines /health on the API service itself. Probing
    # the nginx root only proves that the web frontend is reachable and can
    # therefore mask an API outage.
    base_url = get_settings().dify_internal_url.rstrip("/")
    return probe_http(f"{base_url}/health")


def probe_model_compliance() -> bool:
    settings = get_settings()
    try:
        with get_session_factory()() as db:
            deployments = list(
                db.execute(
                    select(Deployment).where(
                        Deployment.deployment_mode == settings.deployment_mode,
                        Deployment.lifecycle_status != "RETIRED",
                    )
                ).scalars()
            )
            if len(deployments) != 1:
                return False
            result = ComplianceService.validate(
                db,
                tenant_id=deployments[0].tenant_id,
                configured_deployment_mode=settings.deployment_mode,
                app_version=settings.app_version,
                source_commit_sha=settings.source_commit_sha,
            )
            return result.status == "VALID"
    except Exception:  # noqa: BLE001 - capability probe must fail closed
        return False


@app.get("/api/v1/health")
def health() -> JSONResponse:
    checks = {
        "database": probe_database(),
        "keycloak": probe_keycloak(),
    }
    healthy = all(checks.values())
    return JSONResponse(
        status_code=status.HTTP_200_OK
        if healthy
        else status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"status": "HEALTHY" if healthy else "DEGRADED", "checks": checks},
    )


@app.get("/api/v1/runtime/health")
def runtime_health() -> dict[str, object]:
    checks = {"dify": probe_dify(), "model_compliance": probe_model_compliance()}
    return {
        "status": "HEALTHY" if all(checks.values()) else "DEGRADED",
        "checks": checks,
    }


@app.get("/api/v1/version", response_model=VersionResponse)
def version() -> VersionResponse:
    settings = get_settings()
    return VersionResponse(
        app_name=settings.app_name,
        version=settings.app_version,
        environment=settings.environment,
        deployment_mode=settings.deployment_mode,
    )


def verify_bootstrap_token(
    x_aibox_bootstrap_token: Annotated[str | None, Header()] = None,
) -> None:
    expected = get_settings().bootstrap_token.get_secret_value()
    provided = x_aibox_bootstrap_token or ""
    if not hmac.compare_digest(provided, expected):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Bootstrap authorization failed",
        )


def authenticate_bootstrap_identity(
    authorization: Annotated[str | None, Header()] = None,
    x_aibox_bootstrap_token: Annotated[str | None, Header()] = None,
) -> ExternalIdentity:
    # Authenticate corporate identity first so unauthenticated callers cannot
    # use response differences as an oracle for bootstrap-token guesses.
    identity = authenticate_external_identity(authorization)
    verify_bootstrap_token(x_aibox_bootstrap_token)
    return identity


def resolve_identity_context(
    external_identity: Annotated[
        ExternalIdentity, Depends(authenticate_external_identity)
    ],
    db: Annotated[Session, Depends(get_db)],
) -> AIBoxIdentityContext:
    return IdentityContextService.resolve(
        db,
        external_identity,
        get_settings().deployment_mode,
    )


def get_tenant_admin_enrollment_service() -> TenantAdminEnrollmentService:
    return TenantAdminEnrollmentService(
        secret_store=LocalEncryptedSecretStore(EnvironmentMasterKeyProvider())
    )


def require_model_capability(
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
) -> None:
    settings = get_settings()
    try:
        ComplianceService.require_model_capability(
            db,
            tenant_id=context.tenant.tenant_id,
            configured_deployment_mode=settings.deployment_mode,
            app_version=settings.app_version,
            source_commit_sha=settings.source_commit_sha,
        )
    except (ComplianceContextUnavailable, ModelCapabilityUnavailable) as exc:
        raise query_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "query_unavailable",
        ) from exc


def _compliance_response(result: object) -> ComplianceStatusResponse:
    return ComplianceStatusResponse(
        profile=result.profile,
        policy_version=result.policy_version,
        validation_status=result.status,
        reason_codes=list(result.reason_codes),
        validated_at=result.validated_at,
    )


def _validate_compliance_for_context(
    db: Session,
    context: AIBoxIdentityContext,
):
    settings = get_settings()
    return ComplianceService.validate(
        db,
        tenant_id=context.tenant.tenant_id,
        configured_deployment_mode=settings.deployment_mode,
        app_version=settings.app_version,
        source_commit_sha=settings.source_commit_sha,
    )


def get_customer_data_export_service() -> CustomerDataExportService:
    return CustomerDataExportService(
        session_factory=get_session_factory(),
        file_store=get_original_file_store(),
    )


def get_usage_evidence_service() -> UsageEvidenceService:
    return UsageEvidenceService(session_factory=get_session_factory())


@app.get("/api/v1/admin/security/events", response_model=SecurityEventView)
def list_security_events(
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> SecurityEventView:
    if "TENANT_ADMIN" not in context.roles:
        db.add(Event(
            event_type="permission.denied", tenant_id=context.tenant.tenant_id,
            actor_type="USER", actor_id=context.user.user_id, source="gateway",
            severity="INFO", sensitivity="STANDARD", resource_type="security_event_view",
            payload={"result": "DENIED", "requested_scope": "SECURITY_EVENT_READ", "channel": "WEB_API"},
        ))
        db.commit()
        raise HTTPException(status_code=403, detail="只有租戶管理員可查看安全事件。")
    result = SecurityEventViewService.read(db, tenant_id=context.tenant.tenant_id, limit=limit)
    db.add(Event(
        event_type="security.event_viewed", tenant_id=context.tenant.tenant_id,
        actor_type="USER", actor_id=context.user.user_id, source="gateway",
        severity="INFO", sensitivity="STANDARD", resource_type="security_event_view",
        payload={"result": "SUCCESS", "returned_count": len(result.events)},
    ))
    db.commit()
    return result


def get_restore_test_evidence_service() -> RestoreTestEvidenceService:
    settings = get_settings()
    return RestoreTestEvidenceService(
        result_root=settings.restore_test_result_root,
        source_commit_sha=settings.source_commit_sha,
        release_version=settings.app_version,
        configured_deployment_mode=settings.deployment_mode,
    )


def _require_artifact_admin(
    *,
    context: AIBoxIdentityContext,
    db: Session,
    event_prefix: str,
) -> None:
    if "TENANT_ADMIN" in context.roles:
        return
    trace_id = uuid4() if event_prefix == "customer_data_export" else None
    try:
        record_artifact_outcome(
            db,
            event_prefix=event_prefix,
            result="DENIED",
            trace_id=trace_id,
            tenant_id=context.tenant.tenant_id,
            actor_id=context.user.user_id,
        )
        db.commit()
    except Exception:  # noqa: BLE001 - authorization remains fail closed
        db.rollback()
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Tenant administrator role is required",
        headers={"X-Trace-ID": str(trace_id), "Cache-Control": "no-store"} if trace_id else None,
    )


def _record_artifact_failure(
    *,
    context: AIBoxIdentityContext,
    db: Session,
    event_prefix: str,
    deployment_id: UUID | None = None,
    trace_id: UUID | None = None,
) -> None:
    try:
        record_artifact_outcome(
            db,
            event_prefix=event_prefix,
            result="FAILED",
            tenant_id=context.tenant.tenant_id,
            actor_id=context.user.user_id,
            deployment_id=deployment_id,
            trace_id=trace_id,
        )
        db.commit()
    except Exception:  # noqa: BLE001 - original failure remains authoritative
        db.rollback()


def _artifact_response(artifact) -> StreamingResponse:
    return StreamingResponse(
        artifact.iter_bytes(),
        media_type=artifact.media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{artifact.filename}"',
            "Content-Length": str(artifact.size_bytes),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


def _require_customer_export_reauthentication(
    *, context: AIBoxIdentityContext, db: Session, supplied_intent: str | None,
) -> UUID:
    """Export-only proof; successful Audit consumes the locked intent atomically."""
    intent = None
    try:
        try:
            intent_id = UUID(supplied_intent) if supplied_intent else None
        except (ValueError, TypeError, AttributeError):
            intent_id = None
        if intent_id is not None:
            intent = db.scalar(select(Event).where(
                Event.event_id == intent_id,
                Event.tenant_id == context.tenant.tenant_id,
                Event.actor_type == "USER",
                Event.actor_id == context.user.user_id,
                Event.event_type == "customer_data_export.denied",
            ).with_for_update())
        external = getattr(context, "external_identity", None)
        auth_time = getattr(external, "auth_time", None)
        issued_at = getattr(external, "issued_at", None)
        valid = (
            intent is not None
            and intent.tenant_id == context.tenant.tenant_id
            and intent.actor_type == "USER"
            and intent.actor_id == context.user.user_id
            and intent.event_type == "customer_data_export.denied"
            and intent.payload == {
                "operation": "customer_data_export", "result": "DENIED",
                "safe_reason_code": "REAUTHENTICATION_REQUIRED",
            }
            and type(auth_time) is int and type(issued_at) is int
            and 0 <= auth_time <= issued_at
            and intent.occurred_at.tzinfo is not None
            and auth_time > intent.occurred_at.timestamp()
        )
        if valid:
            consumed = db.scalar(select(Event.event_id).where(
                Event.tenant_id == context.tenant.tenant_id,
                Event.actor_type == "USER",
                Event.actor_id == context.user.user_id,
                Event.event_type == "customer_data_export.generated",
                Event.payload["reauth_intent_id"].as_string() == str(intent.event_id),
            ).limit(1))
            if consumed is None:
                return intent.event_id
        # Uniform response for malformed/foreign/stale/consumed proof. No content
        # read, artifact generation or compliance evidence precedes this gate.
        challenge_id = uuid4()
        challenge = Event(
            event_id=challenge_id, trace_id=str(challenge_id), occurred_at=datetime.now(timezone.utc),
            event_type="customer_data_export.denied",
            tenant_id=context.tenant.tenant_id, actor_type="USER",
            actor_id=context.user.user_id, source="gateway.customer_data_export",
            severity="WARNING", sensitivity="STANDARD", resource_type="tenant",
            resource_id=str(context.tenant.tenant_id),
            payload={"operation": "customer_data_export", "result": "DENIED",
                     "safe_reason_code": "REAUTHENTICATION_REQUIRED"},
        )
        db.add(challenge)
        db.commit()
    except Exception as exc:  # noqa: BLE001 - persistence cannot grant a proof
        db.rollback()
        raise HTTPException(status_code=503, detail="匯出驗證暫時無法完成。") from exc
    raise HTTPException(
        status_code=403, detail="CUSTOMER_DATA_EXPORT_REAUTH_REQUIRED",
        headers={"X-AIBox-Reauth-Intent": str(challenge.event_id),
                 "X-Trace-ID": challenge.trace_id, "Cache-Control": "no-store"},
    )


@app.post("/api/v1/admin/exports/customer-data")
def export_customer_data(
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[
        CustomerDataExportService, Depends(get_customer_data_export_service)
    ],
    reauth_intent: Annotated[str | None, Header(alias="X-AIBox-Reauth-Intent")] = None,
) -> StreamingResponse:
    _require_artifact_admin(
        context=context,
        db=db,
        event_prefix="customer_data_export",
    )
    intent_id = _require_customer_export_reauthentication(
        context=context, db=db, supplied_intent=reauth_intent,
    )
    settings = get_settings()
    artifact = None
    try:
        artifact = service.generate(
            tenant_id=context.tenant.tenant_id,
            configured_deployment_mode=settings.deployment_mode,
            source_commit_sha=settings.source_commit_sha,
            release_version=settings.app_version,
        )
        record_generated_artifact(
            db,
            evidence_type="CUSTOMER_DATA_EXPORT",
            artifact_id=artifact.artifact_id,
            artifact_sha256=artifact.sha256,
            tenant_id=context.tenant.tenant_id,
            deployment_id=artifact.deployment_id,
            actor_id=context.user.user_id,
            policy_version=CURRENT_TW_GOV_EVIDENCE_POLICY_VERSION,
            source_commit_sha=settings.source_commit_sha or "",
            release_version=settings.app_version,
            generated_at=artifact.generated_at,
            reauth_intent_id=intent_id,
        )
        db.commit()
    except ReleaseIdentityUnavailable as exc:
        if artifact is not None:
            artifact.close()
        db.rollback()
        _record_artifact_failure(
            context=context,
            db=db,
            event_prefix="customer_data_export",
            trace_id=intent_id,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Export release identity is unavailable",
            headers={"X-Trace-ID": str(intent_id), "Cache-Control": "no-store"},
        ) from exc
    except Exception as exc:
        if artifact is not None:
            artifact.close()
        db.rollback()
        _record_artifact_failure(
            context=context,
            db=db,
            event_prefix="customer_data_export",
            deployment_id=getattr(artifact, "deployment_id", None),
            trace_id=intent_id,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Customer data export is unavailable",
            headers={"X-Trace-ID": str(intent_id), "Cache-Control": "no-store"},
        ) from exc
    response = _artifact_response(artifact)
    response.headers["X-Trace-ID"] = str(intent_id)
    return response


@app.post("/api/v1/admin/reports/usage-evidence")
def generate_usage_evidence(
    period_start: Annotated[datetime, Query()],
    period_end: Annotated[datetime, Query()],
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[UsageEvidenceService, Depends(get_usage_evidence_service)],
) -> StreamingResponse:
    _require_artifact_admin(
        context=context,
        db=db,
        event_prefix="usage_evidence",
    )
    settings = get_settings()
    artifact = None
    try:
        artifact = service.generate(
            tenant_id=context.tenant.tenant_id,
            configured_deployment_mode=settings.deployment_mode,
            period_start=period_start,
            period_end=period_end,
            source_commit_sha=settings.source_commit_sha,
            release_version=settings.app_version,
        )
        record_generated_artifact(
            db,
            evidence_type="USAGE_EVIDENCE",
            artifact_id=artifact.artifact_id,
            artifact_sha256=artifact.sha256,
            tenant_id=context.tenant.tenant_id,
            deployment_id=artifact.deployment_id,
            actor_id=context.user.user_id,
            policy_version=CURRENT_TW_GOV_EVIDENCE_POLICY_VERSION,
            source_commit_sha=settings.source_commit_sha or "",
            release_version=settings.app_version,
            generated_at=artifact.generated_at,
        )
        db.commit()
    except ReleaseIdentityUnavailable as exc:
        if artifact is not None:
            artifact.close()
        db.rollback()
        _record_artifact_failure(
            context=context,
            db=db,
            event_prefix="usage_evidence",
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Usage evidence release identity is unavailable",
        ) from exc
    except ArtifactGenerationError as exc:
        if artifact is not None:
            artifact.close()
        db.rollback()
        _record_artifact_failure(
            context=context,
            db=db,
            event_prefix="usage_evidence",
            deployment_id=getattr(artifact, "deployment_id", None),
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Usage evidence period or artifact is invalid",
        ) from exc
    except Exception as exc:
        if artifact is not None:
            artifact.close()
        db.rollback()
        _record_artifact_failure(
            context=context,
            db=db,
            event_prefix="usage_evidence",
            deployment_id=getattr(artifact, "deployment_id", None),
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Usage evidence is unavailable",
        ) from exc
    return _artifact_response(artifact)


@app.post(
    "/api/v1/admin/recovery/restore-tests/{restore_test_id}/commit-evidence",
    response_model=RestoreTestEvidenceResponse,
)
def commit_restore_test_evidence(
    restore_test_id: UUID,
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[
        RestoreTestEvidenceService, Depends(get_restore_test_evidence_service)
    ],
) -> RestoreTestEvidenceResponse:
    _require_artifact_admin(
        context=context,
        db=db,
        event_prefix="restore_test",
    )
    try:
        outcome = service.commit_evidence(
            db=db,
            tenant_id=context.tenant.tenant_id,
            actor_id=context.user.user_id,
            restore_test_id=restore_test_id,
        )
        db.commit()
    except RestoreTestEvidenceError as exc:
        db.rollback()
        _record_artifact_failure(
            context=context,
            db=db,
            event_prefix="restore_test",
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Actual restore test evidence is invalid",
        ) from exc
    except Exception as exc:
        db.rollback()
        _record_artifact_failure(
            context=context,
            db=db,
            event_prefix="restore_test",
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Actual restore test evidence is unavailable",
        ) from exc
    return RestoreTestEvidenceResponse(
        evidence_record_id=outcome.evidence_record_id,
        restore_test_id=outcome.restore_test_id,
        status="RECORDED",
        replayed=outcome.replayed,
    )


@app.get("/api/v1/compliance/status", response_model=ComplianceStatusResponse)
def compliance_status(
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
) -> ComplianceStatusResponse:
    try:
        return _compliance_response(_validate_compliance_for_context(db, context))
    except ComplianceContextUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Compliance status is unavailable",
        ) from exc


@app.post("/api/v1/admin/compliance/validate", response_model=ComplianceStatusResponse)
def validate_compliance(
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
) -> ComplianceStatusResponse:
    settings = get_settings()
    if "TENANT_ADMIN" not in context.roles:
        try:
            decision_at = datetime.now(timezone.utc)
            correlation_id = uuid4().hex
            deployment = ComplianceService.require_current_deployment(
                db,
                tenant_id=context.tenant.tenant_id,
                configured_deployment_mode=settings.deployment_mode,
            )
            ComplianceAuditService.record(
                db,
                tenant_id=context.tenant.tenant_id,
                deployment_id=deployment.deployment_id,
                actor_id=context.user.user_id,
                profile=deployment.compliance_profile,
                policy_version=deployment.compliance_policy_version,
                validation_status="INVALID",
                reason_codes=("TENANT_ADMIN_REQUIRED",),
                validated_at=decision_at,
                correlation_id=correlation_id,
            )
            db.commit()
        except Exception:  # noqa: BLE001 - authorization remains fail closed
            db.rollback()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant administrator role is required",
        )

    try:
        result = _validate_compliance_for_context(db, context)
        correlation_id = uuid4().hex
        ComplianceAuditService.record(
            db,
            tenant_id=context.tenant.tenant_id,
            deployment_id=result.deployment_id,
            actor_id=context.user.user_id,
            profile=result.profile,
            policy_version=result.policy_version,
            validation_status=result.status,
            reason_codes=result.reason_codes,
            validated_at=result.validated_at,
            correlation_id=correlation_id,
        )
        db.commit()
        return _compliance_response(result)
    except ComplianceContextUnavailable as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Compliance validation is unavailable",
        ) from exc


@app.get("/api/v1/me", response_model=CurrentUserResponse)
def me(
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
) -> CurrentUserResponse:
    return CurrentUserResponse(
        user_id=context.user.user_id,
        display_name=context.user.primary_display_name,
        tenant_id=context.tenant.tenant_id,
        membership_id=context.membership.membership_id,
        membership_status=context.membership.membership_status,
        department_id=context.membership.department_id,
        roles=context.roles,
        identity_provider=context.external_identity.provider,
        authentication_assurance=context.external_identity.assurance,
    )


def get_line_account_link_product_service() -> LineAccountLinkService:
    return LineAccountLinkService()


def _raise_line_identity_link_error(exc: LineAccountLinkError) -> None:
    status_code = (
        status.HTTP_409_CONFLICT
        if exc.code is LineAccountLinkErrorCode.AUTHORITY_CONFLICT
        else status.HTTP_503_SERVICE_UNAVAILABLE
    )
    raise HTTPException(
        status_code=status_code,
        detail={
            "code": "line_identity_link_unavailable",
            "message": "LINE 帳號連結狀態暫時無法使用。",
        },
    ) from None


@app.get(
    "/api/v1/identity/line-link",
    response_model=LineIdentityLinkStatusResponse,
)
def current_line_identity_link(
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[
        LineAccountLinkService,
        Depends(get_line_account_link_product_service),
    ],
) -> LineIdentityLinkStatusResponse:
    try:
        return LineIdentityLinkStatusResponse(
            linked=service.self_line_link_status(db, context=context)
        )
    except LineAccountLinkError as exc:
        _raise_line_identity_link_error(exc)


@app.delete(
    "/api/v1/identity/line-link",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
def delete_current_line_identity_link(
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[
        LineAccountLinkService,
        Depends(get_line_account_link_product_service),
    ],
) -> Response:
    try:
        service.revoke_self_line_link(db, context=context)
    except LineAccountLinkError as exc:
        _raise_line_identity_link_error(exc)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.get("/api/v1/tenant", response_model=CurrentTenantResponse)
def current_tenant(
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
) -> CurrentTenantResponse:
    return CurrentTenantResponse(
        tenant_id=context.tenant.tenant_id,
        name=context.tenant.name,
        status=context.tenant.status,
    )


CURRENT_KNOWLEDGE_BASE_ERROR = {
    "code": "knowledge_base_unavailable",
    "message": "目前無法確認唯一可用的知識庫。",
}


@app.get(
    "/api/v1/knowledge-bases/current",
    response_model=CurrentKnowledgeBaseResponse,
)
def get_current_knowledge_base(
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
) -> CurrentKnowledgeBaseResponse:
    knowledge_bases = db.scalars(
        select(KnowledgeBase)
        .where(
            KnowledgeBase.tenant_id == context.tenant.tenant_id,
            KnowledgeBase.status == "ACTIVE",
        )
        .limit(2)
    ).all()
    if len(knowledge_bases) != 1:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=CURRENT_KNOWLEDGE_BASE_ERROR,
        )
    knowledge_base = knowledge_bases[0]
    return CurrentKnowledgeBaseResponse(
        knowledge_base_id=knowledge_base.knowledge_base_id,
        name=knowledge_base.name,
        status="ACTIVE",
    )


def get_model_provider_configuration_service() -> ModelProviderConfigurationService:
    return ModelProviderConfigurationService(
        secret_store=LocalEncryptedSecretStore(EnvironmentMasterKeyProvider())
    )


def get_google_drive_source_configuration_service(
) -> GoogleDriveSourceConfigurationService:
    return GoogleDriveSourceConfigurationService(
        secret_store=LocalEncryptedSecretStore(EnvironmentMasterKeyProvider())
    )


def get_google_drive_oauth_service() -> GoogleDriveOAuthService:
    settings = get_settings()
    secret_store = LocalEncryptedSecretStore(EnvironmentMasterKeyProvider())
    configuration_service = GoogleDriveSourceConfigurationService(
        secret_store=secret_store
    )
    client_id = (
        settings.google_oauth_client_id.get_secret_value()
        if settings.google_oauth_client_id is not None
        else ""
    )
    client_secret = (
        settings.google_oauth_client_secret.get_secret_value()
        if settings.google_oauth_client_secret is not None
        else ""
    )
    return GoogleDriveOAuthService(
        flow_store=SecretStoreGoogleDriveOAuthFlowStore(secret_store),
        provider=GoogleAuthOAuthlibProvider(
            client_id=client_id,
            client_secret=client_secret,
            redirect_uri=(
                f"{settings.ai_box_public_origin}{GOOGLE_DRIVE_OAUTH_CALLBACK_PATH}"
            ),
        ),
        configuration_service=configuration_service,
        clock=lambda: int(datetime.now(timezone.utc).timestamp()),
    )


def get_background_job_dispatcher(
    db: Annotated[Session, Depends(get_db)],
) -> BackgroundJobDispatcher:
    return PgQueuerBackgroundJobDispatcher(db)


@app.post("/api/v1/reminders", response_model=ReminderResponse, status_code=201)
def create_reminder(request: ReminderCreateRequest,
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    dispatcher: Annotated[BackgroundJobDispatcher, Depends(get_background_job_dispatcher)],
):
    try:
        if request.mode == "ONCE":
            try:
                legacy = ReminderCreate.model_validate(request.model_dump(exclude={"mode"}))
            except ValidationError:
                raise HTTPException(422, "提醒輸入已失效，請重新確認時間與設定") from None
            result = ReminderService.create(db, context.tenant.tenant_id, context.membership.membership_id, legacy, dispatcher)
        else:
            result = ReminderService.create_recurring(db, context.tenant.tenant_id, context.membership.membership_id, request, dispatcher)
        db.commit()
        return result
    except Exception:
        db.rollback()
        raise


@app.get("/api/v1/reminders", response_model=list[ReminderResponse])
def list_reminders(context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
):
    return ReminderService.list(db, context.tenant.tenant_id, context.membership.membership_id)


@app.get("/api/v1/reminders/{reminder_id}/runs", response_model=list[ReminderRunResponse])
def reminder_runs(reminder_id: UUID,
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
):
    return ReminderService.runs(db, context.tenant.tenant_id, context.membership.membership_id, reminder_id)


@app.post("/api/v1/reminders/{reminder_id}/enabled", response_model=ReminderResponse)
def set_reminder_enabled(reminder_id: UUID, request: ReminderEnabledRequest,
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    dispatcher: Annotated[BackgroundJobDispatcher, Depends(get_background_job_dispatcher)],
):
    try:
        result = ReminderService.set_enabled(db, context.tenant.tenant_id, context.membership.membership_id,
            reminder_id, request.enabled, dispatcher)
        db.commit()
        return result
    except Exception:
        db.rollback()
        raise


@app.post("/api/v1/reminders/{reminder_id}/run-now", response_model=ReminderRunResponse)
def run_reminder_now(reminder_id: UUID,
    idempotency_key: Annotated[UUID, Header(alias="Idempotency-Key")],
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    dispatcher: Annotated[BackgroundJobDispatcher, Depends(get_background_job_dispatcher)],
):
    try:
        result = ReminderService.run_now(db, context.tenant.tenant_id, context.membership.membership_id,
            reminder_id, idempotency_key, dispatcher)
        db.commit()
        return result
    except Exception:
        db.rollback()
        raise


def get_nas_smb_source_configuration_service() -> NasSmbSourceConfigurationService:
    return NasSmbSourceConfigurationService(
        secret_store=LocalEncryptedSecretStore(EnvironmentMasterKeyProvider())
    )


def _require_google_drive_source_admin(
    *,
    context: AIBoxIdentityContext,
    db: Session,
    action: str,
) -> None:
    if "TENANT_ADMIN" in context.roles:
        return
    db.add(
        Event(
            event_type="knowledge_source.configuration.denied",
            tenant_id=context.tenant.tenant_id,
            actor_type="USER",
            actor_id=context.user.user_id,
            source="gateway",
            severity="WARNING",
            sensitivity="STANDARD",
            resource_type="knowledge_source",
            payload={
                "action": action,
                "result": "DENIED",
                "safe_reason_code": "TENANT_ADMIN_REQUIRED",
                "source_type": "GOOGLE_DRIVE",
            },
        )
    )
    db.commit()
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Tenant administrator role is required",
    )


_GOOGLE_DRIVE_SOURCE_ERROR_MESSAGES = {
    "GOOGLE_DRIVE_SOURCE_ALREADY_CONFIGURED": "Google Drive 資料來源已完成設定。",
    "GOOGLE_DRIVE_SOURCE_KNOWLEDGE_BASE_UNAVAILABLE": "指定的知識庫不存在或不可用。",
    "GOOGLE_DRIVE_SOURCE_RUNTIME_UNAVAILABLE": "指定知識庫尚未具備可用的知識 Runtime。",
    "GOOGLE_DRIVE_SOURCE_AUTHORIZATION_INVALID": "Google Drive 授權資料無效或已失效。",
    "GOOGLE_DRIVE_SOURCE_FOLDER_INVALID": "指定的 Google Drive 資料夾不存在或不符合目前支援範圍。",
    "GOOGLE_DRIVE_SOURCE_PROVIDER_UNAVAILABLE": "Google Drive 暫時無法使用。",
    "GOOGLE_DRIVE_SOURCE_REAUTHORIZATION_NOT_REQUIRED": "Google Drive 資料來源目前不需要重新授權。",
    "GOOGLE_DRIVE_SOURCE_CREDENTIAL_CUSTODY_AMBIGUOUS": "Google Drive 憑證狀態不一致，已拒絕重新授權。",
}


def _raise_google_drive_source_http_error(
    exc: GoogleDriveSourceConfigurationError,
) -> None:
    if exc.code in {
        "GOOGLE_DRIVE_SOURCE_AUTHORIZATION_INVALID",
        "GOOGLE_DRIVE_SOURCE_FOLDER_INVALID",
    }:
        status_code = status.HTTP_400_BAD_REQUEST
    elif exc.code == "GOOGLE_DRIVE_SOURCE_KNOWLEDGE_BASE_UNAVAILABLE":
        status_code = status.HTTP_404_NOT_FOUND
    elif exc.code in {
        "GOOGLE_DRIVE_SOURCE_ALREADY_CONFIGURED",
        "GOOGLE_DRIVE_SOURCE_RUNTIME_UNAVAILABLE",
        "GOOGLE_DRIVE_SOURCE_REAUTHORIZATION_NOT_REQUIRED",
    }:
        status_code = status.HTTP_409_CONFLICT
    else:
        status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    raise HTTPException(
        status_code=status_code,
        detail={
            "code": exc.code,
            "message": _GOOGLE_DRIVE_SOURCE_ERROR_MESSAGES.get(
                exc.code,
                "Google Drive 資料來源管理暫時無法使用。",
            ),
        },
    ) from None


@app.get(
    "/api/v1/admin/knowledge-sources/google-drive",
    response_model=GoogleDriveSourceConfigurationResponse,
)
def get_google_drive_source_configuration(
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[
        GoogleDriveSourceConfigurationService,
        Depends(get_google_drive_source_configuration_service),
    ],
) -> GoogleDriveSourceConfigurationResponse:
    _require_google_drive_source_admin(
        context=context,
        db=db,
        action="get_google_drive_source_configuration",
    )
    try:
        return service.status(db, tenant_id=context.tenant.tenant_id)
    except GoogleDriveSourceConfigurationError as exc:
        _raise_google_drive_source_http_error(exc)


@app.post(
    "/api/v1/admin/knowledge-sources/google-drive",
    response_model=GoogleDriveSourceConfigurationResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_google_drive_source_configuration(
    payload: GoogleDriveSourceConfigurationRequest,
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[
        GoogleDriveSourceConfigurationService,
        Depends(get_google_drive_source_configuration_service),
    ],
) -> GoogleDriveSourceConfigurationResponse:
    _require_google_drive_source_admin(
        context=context,
        db=db,
        action="create_google_drive_source_configuration",
    )
    try:
        return service.create(db, context=context, request=payload)
    except GoogleDriveSourceConfigurationError as exc:
        _raise_google_drive_source_http_error(exc)


@app.post(
    "/api/v1/admin/knowledge-sources/google-drive/reauthorize",
    response_model=GoogleDriveSourceConfigurationResponse,
)
def reauthorize_google_drive_source_configuration(
    payload: GoogleDriveSourceReauthorizationRequest,
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[
        GoogleDriveSourceConfigurationService,
        Depends(get_google_drive_source_configuration_service),
    ],
) -> GoogleDriveSourceConfigurationResponse:
    _require_google_drive_source_admin(
        context=context,
        db=db,
        action="reauthorize_google_drive_source_configuration",
    )
    try:
        return service.reauthorize(db, context=context, request=payload)
    except GoogleDriveSourceConfigurationError as exc:
        _raise_google_drive_source_http_error(exc)


_GOOGLE_DRIVE_OAUTH_ERROR_MESSAGES = {
    "GOOGLE_DRIVE_OAUTH_NOT_CONFIGURED": "Google Drive OAuth 尚未完成部署設定。",
    "GOOGLE_DRIVE_OAUTH_FOLDER_REQUIRED": "首次連結時必須選擇 Google Drive 資料夾。",
    "GOOGLE_DRIVE_OAUTH_SELECTOR_FORBIDDEN": "重新授權不得變更資料來源範圍。",
    "GOOGLE_DRIVE_OAUTH_REAUTHORIZATION_NOT_REQUIRED": "Google Drive 資料來源目前不需要重新授權。",
    "GOOGLE_DRIVE_OAUTH_KNOWLEDGE_BASE_UNAVAILABLE": "目前沒有唯一可用的知識庫。",
    "GOOGLE_DRIVE_OAUTH_FLOW_EXPIRED": "Google Drive 授權流程已逾時，請重新開始。",
    "GOOGLE_DRIVE_OAUTH_BROWSER_MISMATCH": "Google Drive 授權流程與目前瀏覽器不符。",
    "GOOGLE_DRIVE_OAUTH_STATE_MISMATCH": "Google Drive 授權狀態驗證失敗。",
    "GOOGLE_DRIVE_OAUTH_FINALIZE_DENIED": "目前身分無權完成 Google Drive 授權。",
    "GOOGLE_DRIVE_OAUTH_SCOPE_INVALID": "Google Drive 授權範圍不符合目前設定。",
    "GOOGLE_DRIVE_OAUTH_REFRESH_TOKEN_REQUIRED": "Google 未提供可持續使用的重新整理憑證。",
}


def _raise_google_drive_oauth_http_error(exc: GoogleDriveOAuthError) -> None:
    if exc.code == "GOOGLE_DRIVE_OAUTH_FLOW_EXPIRED":
        status_code = status.HTTP_408_REQUEST_TIMEOUT
    elif exc.code == "GOOGLE_DRIVE_OAUTH_FINALIZE_DENIED":
        status_code = status.HTTP_403_FORBIDDEN
    elif exc.code in {
        "GOOGLE_DRIVE_OAUTH_SELECTOR_FORBIDDEN",
        "GOOGLE_DRIVE_OAUTH_REAUTHORIZATION_NOT_REQUIRED",
        "GOOGLE_DRIVE_OAUTH_FLOW_UNAVAILABLE",
    }:
        status_code = status.HTTP_409_CONFLICT
    elif exc.code in {
        "GOOGLE_DRIVE_OAUTH_FOLDER_REQUIRED",
        "GOOGLE_DRIVE_OAUTH_BROWSER_MISMATCH",
        "GOOGLE_DRIVE_OAUTH_STATE_MISMATCH",
        "GOOGLE_DRIVE_OAUTH_PROVIDER_INVALID",
        "GOOGLE_DRIVE_OAUTH_CREDENTIAL_INVALID",
        "GOOGLE_DRIVE_OAUTH_SCOPE_INVALID",
        "GOOGLE_DRIVE_OAUTH_REFRESH_TOKEN_REQUIRED",
    }:
        status_code = status.HTTP_400_BAD_REQUEST
    else:
        status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    raise HTTPException(
        status_code=status_code,
        detail={
            "code": exc.code,
            "message": _GOOGLE_DRIVE_OAUTH_ERROR_MESSAGES.get(
                exc.code,
                "Google Drive 授權暫時無法完成。",
            ),
        },
        headers={
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
            "Referrer-Policy": "no-referrer",
        },
    ) from None


@app.post(
    "/api/v1/knowledge-sources/google-drive/oauth/start",
    response_model=GoogleDriveOAuthStartResponse,
)
def start_google_drive_oauth(
    payload: GoogleDriveOAuthStartRequest,
    response: Response,
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[GoogleDriveOAuthService, Depends(get_google_drive_oauth_service)],
) -> GoogleDriveOAuthStartResponse:
    _require_google_drive_source_admin(
        context=context,
        db=db,
        action="start_google_drive_oauth",
    )
    try:
        result = service.start(
            db,
            context=context,
            selected_folder_id=payload.selected_folder_id,
        )
    except GoogleDriveOAuthError as exc:
        _raise_google_drive_oauth_http_error(exc)
    response.set_cookie(
        key=result.cookie_name,
        value=result.cookie_value,
        max_age=result.max_age,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return GoogleDriveOAuthStartResponse(authorization_url=result.authorization_url)


@app.get("/api/v1/integrations/google-drive/oauth/callback")
def callback_google_drive_oauth(
    state: Annotated[str, Query(min_length=40, max_length=128)],
    code: Annotated[str, Query(min_length=1, max_length=4096)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[GoogleDriveOAuthService, Depends(get_google_drive_oauth_service)],
    flow_cookie: Annotated[str | None, Cookie(alias=GOOGLE_DRIVE_OAUTH_COOKIE)] = None,
) -> RedirectResponse:
    try:
        result = service.callback(
            db,
            flow_cookie=flow_cookie or "",
            state=state,
            code=code,
        )
    except GoogleDriveOAuthError as exc:
        _raise_google_drive_oauth_http_error(exc)
    return RedirectResponse(
        url=result.result_path,
        status_code=status.HTTP_303_SEE_OTHER,
        headers={
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
            "Referrer-Policy": "no-referrer",
        },
    )


@app.post(
    "/api/v1/knowledge-sources/google-drive/oauth/finalize",
    response_model=GoogleDriveSourceConfigurationResponse,
)
def finalize_google_drive_oauth(
    response: Response,
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[GoogleDriveOAuthService, Depends(get_google_drive_oauth_service)],
    flow_cookie: Annotated[str | None, Cookie(alias=GOOGLE_DRIVE_OAUTH_COOKIE)] = None,
) -> GoogleDriveSourceConfigurationResponse:
    _require_google_drive_source_admin(
        context=context,
        db=db,
        action="finalize_google_drive_oauth",
    )
    try:
        result = service.finalize(
            db,
            context=context,
            flow_cookie=flow_cookie or "",
        )
    except GoogleDriveOAuthError as exc:
        _raise_google_drive_oauth_http_error(exc)
    response.delete_cookie(
        key=GOOGLE_DRIVE_OAUTH_COOKIE,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return result


@app.get(
    "/api/v1/knowledge-sources/google-drive/status",
    response_model=GoogleDriveSourceConfigurationResponse,
)
def get_google_drive_public_status(
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[
        GoogleDriveSourceConfigurationService,
        Depends(get_google_drive_source_configuration_service),
    ],
) -> GoogleDriveSourceConfigurationResponse:
    _require_google_drive_source_admin(
        context=context,
        db=db,
        action="get_google_drive_public_status",
    )
    try:
        return service.status(db, tenant_id=context.tenant.tenant_id)
    except GoogleDriveSourceConfigurationError as exc:
        _raise_google_drive_source_http_error(exc)


@app.post(
    "/api/v1/knowledge-sources/google-drive/sync",
    response_model=GoogleDriveSyncOperationResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def enqueue_google_drive_public_sync(
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[
        GoogleDriveSourceConfigurationService,
        Depends(get_google_drive_source_configuration_service),
    ],
    dispatcher: Annotated[
        BackgroundJobDispatcher,
        Depends(get_background_job_dispatcher),
    ],
) -> GoogleDriveSyncOperationResponse:
    _require_google_drive_source_admin(
        context=context,
        db=db,
        action="enqueue_google_drive_public_sync",
    )
    try:
        current = service.status(db, tenant_id=context.tenant.tenant_id)
    except GoogleDriveSourceConfigurationError as exc:
        _raise_google_drive_source_http_error(exc)
    if not current.configured or current.source_id is None or current.selected_folder_id is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "GOOGLE_DRIVE_SOURCE_NOT_CONFIGURED",
                "message": "Google Drive 資料來源尚未完成設定。",
            },
        )
    if not current.credential_configured or current.sync_status == "AUTH_REQUIRED":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "GOOGLE_DRIVE_SOURCE_AUTHORIZATION_REQUIRED",
                "message": "Google Drive 資料來源需要重新授權。",
            },
        )
    payload = GoogleDriveSyncJobPayload(
        tenant_id=context.tenant.tenant_id,
        source_id=current.source_id,
        selected_folder_id=current.selected_folder_id,
        actor_membership_id=context.membership.membership_id,
        observed_sync_generation=current.sync_generation,
    )
    try:
        enqueued = dispatcher.enqueue_google_drive_sync(payload)
        if enqueued:
            db.add(
                Event(
                    event_type="knowledge_source.sync_requested",
                    tenant_id=context.tenant.tenant_id,
                    actor_type="USER",
                    actor_id=context.user.user_id,
                    source="gateway",
                    severity="INFO",
                    sensitivity="STANDARD",
                    resource_type="knowledge_source",
                    resource_id=str(current.source_id),
                    payload={
                        "status": "QUEUED",
                        "sync_generation": current.sync_generation,
                        "source_type": "GOOGLE_DRIVE",
                    },
                )
            )
        db.commit()
    except Exception:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "GOOGLE_DRIVE_SYNC_QUEUE_UNAVAILABLE",
                "message": "Google Drive 同步暫時無法排入處理。",
            },
        ) from None
    return GoogleDriveSyncOperationResponse()


def _require_nas_smb_source_admin(
    *, context: AIBoxIdentityContext, db: Session, action: str
) -> None:
    if "TENANT_ADMIN" in context.roles:
        return
    db.add(
        Event(
            event_type="knowledge_source.configuration.denied",
            tenant_id=context.tenant.tenant_id,
            actor_type="USER",
            actor_id=context.user.user_id,
            source="gateway",
            severity="WARNING",
            sensitivity="STANDARD",
            resource_type="knowledge_source",
            payload={
                "action": action,
                "result": "DENIED",
                "safe_reason_code": "TENANT_ADMIN_REQUIRED",
                "source_type": "NAS_SMB",
            },
        )
    )
    db.commit()
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Tenant administrator role is required",
    )


_NAS_SMB_SOURCE_ERROR_MESSAGES = {
    "NAS_SMB_SOURCE_ALREADY_CONFIGURED": "NAS / SMB 資料來源已完成設定。",
    "NAS_SMB_SOURCE_KNOWLEDGE_BASE_UNAVAILABLE": "指定的知識庫不存在或不可用。",
    "NAS_SMB_SOURCE_RUNTIME_UNAVAILABLE": "指定知識庫尚未具備可用的知識 Runtime。",
}


def get_nas_smb_acl_policy_service() -> NasSmbSourceAclPolicyService:
    return NasSmbSourceAclPolicyService()


def _raise_nas_acl_http_error(exc: NasSmbSourceAclPolicyError) -> None:
    code = exc.code
    if code == "SOURCE_ACL_POLICY_REAUTH_REQUIRED":
        http_status, message = 403, "請重新登入公司帳號，再確認啟用此存取草稿。"
    elif code == "SOURCE_ACL_POLICY_ADMIN_REQUIRED":
        http_status, message = 403, "需要目前有效的租戶管理員權限。"
    elif code == "SOURCE_ACL_POLICY_SOURCE_UNAVAILABLE":
        http_status, message = 404, "NAS 資料區不存在或不可用。"
    elif code == "SOURCE_ACL_POLICY_SUBJECT_INVALID":
        http_status, message = 422, "請選擇目前租戶內有效且不重複的存取對象。"
    elif code == "SOURCE_ACL_POLICY_VERSION_CONFLICT":
        http_status, message = 409, "資料區政策已變更，請重新讀取後再操作。"
    elif code in {"SOURCE_ACL_PROVENANCE_DRIFT", "SOURCE_ACL_POLICY_LEGACY_RESOLUTION_REQUIRED",
                  "SOURCE_ACL_POLICY_LEGACY_RESOLUTION_INVALID"}:
        http_status, message = 409, "資料區既有權限需要確認或修復，尚未變更政策。"
    else:
        http_status, message = 503, "NAS 資料區政策暫時無法處理。"
    raise HTTPException(status_code=http_status, detail={"code": code, "message": message}) from None


@app.get("/api/v1/admin/knowledge-sources/nas-smb/acl-policy", response_model=NasSmbAclPolicyResponse)
def get_nas_smb_acl_policy(
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[NasSmbSourceAclPolicyService, Depends(get_nas_smb_acl_policy_service)],
):
    _require_nas_smb_source_admin(context=context, db=db, action="get_nas_smb_acl_policy")
    try:
        return service.status(db, context=context)
    except NasSmbSourceAclPolicyError as exc:
        _raise_nas_acl_http_error(exc)


@app.put("/api/v1/admin/knowledge-sources/nas-smb/acl-policy", response_model=NasSmbAclPolicyResponse)
def save_nas_smb_acl_policy(
    payload: NasSmbAclDraftRequest,
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[NasSmbSourceAclPolicyService, Depends(get_nas_smb_acl_policy_service)],
):
    _require_nas_smb_source_admin(context=context, db=db, action="save_nas_smb_acl_policy")
    try:
        service.save_draft(db, context=context, expected_version=payload.expected_version,
                           subjects=tuple((s.subject_type, s.subject_id) for s in payload.subjects))
        return service.status(db, context=context)
    except NasSmbSourceAclPolicyError as exc:
        _raise_nas_acl_http_error(exc)


@app.post("/api/v1/admin/knowledge-sources/nas-smb/acl-policy/activate", response_model=NasSmbAclPolicyResponse)
def activate_nas_smb_acl_policy(
    payload: NasSmbAclActivateRequest,
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[NasSmbSourceAclPolicyService, Depends(get_nas_smb_acl_policy_service)],
):
    _require_nas_smb_source_admin(context=context, db=db, action="activate_nas_smb_acl_policy")
    try:
        service.activate(db, context=context, expected_version=payload.expected_version,
                         legacy_resolution=payload.legacy_resolution)
        return service.status(db, context=context)
    except NasSmbSourceAclPolicyError as exc:
        if exc.code == "SOURCE_ACL_POLICY_REAUTH_REQUIRED":
            db.add(Event(
                event_type="knowledge_source.configuration.denied",
                tenant_id=context.tenant.tenant_id,
                actor_type="USER", actor_id=context.user.user_id,
                source="gateway", severity="WARNING", sensitivity="STANDARD",
                resource_type="knowledge_source",
                payload={"action": "activate_nas_smb_acl_policy", "result": "DENIED",
                         "safe_reason_code": "REAUTHENTICATION_REQUIRED", "source_type": "NAS_SMB"},
            ))
            db.commit()
        _raise_nas_acl_http_error(exc)


@app.post("/api/v1/admin/knowledge-sources/nas-smb/acl-policy/revoke", response_model=NasSmbAclPolicyResponse)
def revoke_nas_smb_acl_policy(
    payload: NasSmbAclVersionRequest,
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[NasSmbSourceAclPolicyService, Depends(get_nas_smb_acl_policy_service)],
):
    _require_nas_smb_source_admin(context=context, db=db, action="revoke_nas_smb_acl_policy")
    try:
        service.revoke(db, context=context, expected_version=payload.expected_version)
        return service.status(db, context=context)
    except NasSmbSourceAclPolicyError as exc:
        _raise_nas_acl_http_error(exc)


def _raise_nas_smb_source_http_error(exc: NasSmbSourceConfigurationError) -> None:
    if exc.code == "NAS_SMB_SOURCE_KNOWLEDGE_BASE_UNAVAILABLE":
        status_code = status.HTTP_404_NOT_FOUND
    elif exc.code in {
        "NAS_SMB_SOURCE_ALREADY_CONFIGURED",
        "NAS_SMB_SOURCE_RUNTIME_UNAVAILABLE",
    }:
        status_code = status.HTTP_409_CONFLICT
    else:
        status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    raise HTTPException(
        status_code=status_code,
        detail={
            "code": exc.code,
            "message": _NAS_SMB_SOURCE_ERROR_MESSAGES.get(
                exc.code, "NAS / SMB 資料來源管理暫時無法使用。"
            ),
        },
    ) from None


@app.get(
    "/api/v1/admin/knowledge-sources/nas-smb",
    response_model=NasSmbSourceConfigurationResponse,
)
def get_nas_smb_source_configuration(
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[
        NasSmbSourceConfigurationService,
        Depends(get_nas_smb_source_configuration_service),
    ],
) -> NasSmbSourceConfigurationResponse:
    _require_nas_smb_source_admin(
        context=context, db=db, action="get_nas_smb_source_configuration"
    )
    try:
        return service.status(db, tenant_id=context.tenant.tenant_id)
    except NasSmbSourceConfigurationError as exc:
        _raise_nas_smb_source_http_error(exc)


@app.post(
    "/api/v1/admin/knowledge-sources/nas-smb",
    response_model=NasSmbSourceConfigurationResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_nas_smb_source_configuration(
    payload: NasSmbSourceConfigurationRequest,
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[
        NasSmbSourceConfigurationService,
        Depends(get_nas_smb_source_configuration_service),
    ],
) -> NasSmbSourceConfigurationResponse:
    _require_nas_smb_source_admin(
        context=context, db=db, action="create_nas_smb_source_configuration"
    )
    try:
        return service.create(db, context=context, request=payload)
    except NasSmbSourceConfigurationError as exc:
        _raise_nas_smb_source_http_error(exc)


@app.post(
    "/api/v1/admin/knowledge-sources/nas-smb/sync",
    response_model=NasSmbSyncOperationResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def enqueue_nas_smb_source_sync(
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[
        NasSmbSourceConfigurationService,
        Depends(get_nas_smb_source_configuration_service),
    ],
    dispatcher: Annotated[
        BackgroundJobDispatcher,
        Depends(get_background_job_dispatcher),
    ],
) -> NasSmbSyncOperationResponse:
    _require_nas_smb_source_admin(
        context=context,
        db=db,
        action="enqueue_nas_smb_source_sync",
    )
    try:
        current = service.status(db, tenant_id=context.tenant.tenant_id)
    except NasSmbSourceConfigurationError as exc:
        _raise_nas_smb_source_http_error(exc)
    if not current.configured or current.source_id is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "NAS_SMB_SOURCE_NOT_CONFIGURED",
                "message": "NAS / SMB 資料來源尚未完成設定。",
            },
        )
    if not current.credential_configured or current.sync_status == "AUTH_REQUIRED":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "NAS_SMB_SOURCE_AUTHORIZATION_REQUIRED",
                "message": "NAS / SMB 資料來源需要重新設定憑證。",
            },
        )
    payload = NasSmbSyncJobPayload(
        tenant_id=context.tenant.tenant_id,
        source_id=current.source_id,
        actor_membership_id=context.membership.membership_id,
        observed_sync_generation=current.sync_generation,
    )
    try:
        enqueued = dispatcher.enqueue_nas_smb_sync(payload)
        if enqueued:
            db.add(
                Event(
                    event_type="knowledge_source.sync_requested",
                    tenant_id=context.tenant.tenant_id,
                    actor_type="USER",
                    actor_id=context.user.user_id,
                    source="gateway",
                    severity="INFO",
                    sensitivity="STANDARD",
                    resource_type="knowledge_source",
                    resource_id=str(current.source_id),
                    payload={
                        "status": "QUEUED",
                        "sync_generation": current.sync_generation,
                        "source_type": "NAS_SMB",
                    },
                )
            )
        db.commit()
    except Exception:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "NAS_SMB_SYNC_QUEUE_UNAVAILABLE",
                "message": "NAS / SMB 同步暫時無法排入處理。",
            },
        ) from None
    return NasSmbSyncOperationResponse()


def _require_model_provider_admin(
    *,
    context: AIBoxIdentityContext,
    db: Session,
    action: str,
) -> None:
    if "TENANT_ADMIN" in context.roles:
        return
    db.add(
        Event(
            event_type="model_provider.configuration.denied",
            tenant_id=context.tenant.tenant_id,
            actor_type="USER",
            actor_id=context.user.user_id,
            source="gateway",
            severity="WARNING",
            payload={
                "action": action,
                "result": "DENIED",
                "safe_reason_code": "TENANT_ADMIN_REQUIRED",
                "credential_changed": False,
            },
        )
    )
    db.commit()
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Tenant administrator role is required",
    )


_MODEL_PROVIDER_ERROR_MESSAGES = {
    "MODEL_PROVIDER_API_KEY_REQUIRED": "首次設定模型 Provider 時必須輸入 API Key。",
    "MODEL_PROVIDER_CONFIGURATION_INVALID": "模型 Provider 設定格式無效。",
    "MODEL_PROVIDER_ALIAS_CHANGE_REQUIRES_REPLACEMENT": "目前模型名稱已由 Answer Workflow 使用；請保留此名稱，只調整上游模型名稱。",
    "MODEL_PROVIDER_CHANGE_ALREADY_PENDING": "已有模型 Provider 變更等待處理。",
    "MODEL_PROVIDER_CONFIGURATION_UNAVAILABLE": "尚未建立模型 Provider 設定。",
}


def _raise_model_provider_http_error(exc: ModelProviderConfigurationError) -> None:
    if exc.code in {
        "MODEL_PROVIDER_API_KEY_REQUIRED",
        "MODEL_PROVIDER_CONFIGURATION_INVALID",
    }:
        status_code = status.HTTP_400_BAD_REQUEST
    elif exc.code in {
        "MODEL_PROVIDER_ALIAS_CHANGE_REQUIRES_REPLACEMENT",
        "MODEL_PROVIDER_CHANGE_ALREADY_PENDING",
        "MODEL_PROVIDER_OPERATION_DUPLICATE",
        "MODEL_PROVIDER_CREDENTIAL_CUSTODY_AMBIGUOUS",
        "MODEL_PROVIDER_CONFIGURATION_UNAVAILABLE",
    }:
        status_code = status.HTTP_409_CONFLICT
    else:
        status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    raise HTTPException(
        status_code=status_code,
        detail={
            "code": exc.code,
            "message": _MODEL_PROVIDER_ERROR_MESSAGES.get(
                exc.code,
                "模型 Provider 管理暫時無法使用。",
            ),
        },
    ) from None


@app.get(
    "/api/v1/admin/model-provider",
    response_model=ModelProviderConfigurationResponse,
)
def get_model_provider_configuration(
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[
        ModelProviderConfigurationService,
        Depends(get_model_provider_configuration_service),
    ],
) -> ModelProviderConfigurationResponse:
    _require_model_provider_admin(
        context=context,
        db=db,
        action="get_model_provider_configuration",
    )
    try:
        return service.status(db, tenant_id=context.tenant.tenant_id)
    except ModelProviderConfigurationError as exc:
        _raise_model_provider_http_error(exc)


@app.put(
    "/api/v1/admin/model-provider",
    response_model=ModelProviderOperationResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def put_model_provider_configuration(
    payload: ModelProviderConfigurationRequest,
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[
        ModelProviderConfigurationService,
        Depends(get_model_provider_configuration_service),
    ],
) -> ModelProviderOperationResponse:
    _require_model_provider_admin(
        context=context,
        db=db,
        action="put_model_provider_configuration",
    )
    try:
        return service.request_update(db, context=context, request=payload)
    except ModelProviderConfigurationError as exc:
        _raise_model_provider_http_error(exc)


@app.post(
    "/api/v1/admin/model-provider/validate",
    response_model=ModelProviderOperationResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def validate_model_provider(
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[
        ModelProviderConfigurationService,
        Depends(get_model_provider_configuration_service),
    ],
) -> ModelProviderOperationResponse:
    _require_model_provider_admin(
        context=context,
        db=db,
        action="validate_model_provider",
    )
    try:
        return service.request_action(db, context=context, action="VALIDATE")
    except ModelProviderConfigurationError as exc:
        _raise_model_provider_http_error(exc)


@app.post(
    "/api/v1/admin/model-provider/rebind",
    response_model=ModelProviderOperationResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def rebind_model_provider(
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[
        ModelProviderConfigurationService,
        Depends(get_model_provider_configuration_service),
    ],
) -> ModelProviderOperationResponse:
    _require_model_provider_admin(
        context=context,
        db=db,
        action="rebind_model_provider",
    )
    try:
        return service.request_action(db, context=context, action="REBIND")
    except ModelProviderConfigurationError as exc:
        _raise_model_provider_http_error(exc)


def get_query_secret_store() -> SecretStore:
    return LocalEncryptedSecretStore(EnvironmentMasterKeyProvider())


def get_line_secret_store() -> SecretStore:
    return LocalEncryptedSecretStore(EnvironmentMasterKeyProvider())


def get_line_channel_configuration_service(
    secret_store: Annotated[SecretStore, Depends(get_line_secret_store)],
) -> LineChannelConfigurationService:
    return LineChannelConfigurationService(secret_store=secret_store)


def _require_line_channel_admin(
    *, context: AIBoxIdentityContext, db: Session, action: str
) -> None:
    if "TENANT_ADMIN" in context.roles:
        return
    db.add(
        Event(
            event_type="line_channel.configuration.denied",
            tenant_id=context.tenant.tenant_id,
            actor_type="USER",
            actor_id=context.user.user_id,
            source="gateway",
            severity="WARNING",
            sensitivity="STANDARD",
            resource_type="line_channel_binding",
            payload={
                "action": action,
                "result": "DENIED",
                "safe_reason_code": "TENANT_ADMIN_REQUIRED",
            },
        )
    )
    db.commit()
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Tenant administrator role is required",
    )


_LINE_CHANNEL_ERROR_MESSAGES = {
    "LINE_CHANNEL_ALREADY_CONFIGURED": "LINE Channel 已完成或正在進行設定。",
    "LINE_CHANNEL_AUTHORIZATION_INVALID": "LINE Channel Access Token 無效。",
    "LINE_CHANNEL_PROVIDER_RESPONSE_INVALID": "LINE Provider 回應格式無效。",
    "LINE_CHANNEL_PROVIDER_UNAVAILABLE": "LINE Provider 暫時無法使用。",
    "LINE_CHANNEL_ADMIN_CONTEXT_INVALID": "目前管理員身分已失效。",
    "LINE_CHANNEL_CONFIGURATION_INCOMPLETE": "LINE Channel 設定不完整。",
}


def _raise_line_channel_http_error(exc: LineChannelConfigurationError) -> None:
    if exc.code in {"LINE_CHANNEL_AUTHORIZATION_INVALID", "LINE_CHANNEL_PROVIDER_RESPONSE_INVALID"}:
        status_code = status.HTTP_400_BAD_REQUEST
    elif exc.code == "LINE_CHANNEL_ADMIN_CONTEXT_INVALID":
        status_code = status.HTTP_403_FORBIDDEN
    elif exc.code == "LINE_CHANNEL_ALREADY_CONFIGURED":
        status_code = status.HTTP_409_CONFLICT
    else:
        status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    raise HTTPException(
        status_code=status_code,
        detail={
            "code": exc.code,
            "message": _LINE_CHANNEL_ERROR_MESSAGES.get(
                exc.code, "LINE Channel 管理暫時無法使用。"
            ),
        },
    ) from None


@app.get("/api/v1/admin/line-channel", response_model=LineChannelConfigurationResponse)
def get_line_channel_configuration(
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[
        LineChannelConfigurationService,
        Depends(get_line_channel_configuration_service),
    ],
) -> LineChannelConfigurationResponse:
    _require_line_channel_admin(
        context=context, db=db, action="get_line_channel_configuration"
    )
    try:
        return service.status(db, tenant_id=context.tenant.tenant_id)
    except LineChannelConfigurationError as exc:
        _raise_line_channel_http_error(exc)


@app.put("/api/v1/admin/line-channel", response_model=LineChannelConfigurationResponse)
def put_line_channel_configuration(
    payload: LineChannelConfigurationRequest,
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[
        LineChannelConfigurationService,
        Depends(get_line_channel_configuration_service),
    ],
) -> LineChannelConfigurationResponse:
    _require_line_channel_admin(
        context=context, db=db, action="put_line_channel_configuration"
    )
    try:
        return service.configure(db, context=context, request=payload)
    except LineChannelConfigurationError as exc:
        _raise_line_channel_http_error(exc)


def get_line_webhook_adapter(
    secret_store: Annotated[SecretStore, Depends(get_line_secret_store)],
) -> LineWebhookAdapter:
    settings = get_settings()
    account_link_runtime = _line_account_link_runtime
    if account_link_runtime is None:
        raise RuntimeError("LINE account-link runtime is not initialized")
    messaging_adapter = LineMessagingAdapter(secret_store=secret_store)
    message_service = LineMessageService(
        retrieval_provider=DifyRetrievalAdapterProvider(
            secret_store=secret_store,
            base_url=settings.dify_internal_url,
        ),
        workflow_provider=DifyAnswerWorkflowProvider(
            secret_store=secret_store,
            base_url=settings.dify_internal_url,
        ),
        messaging_adapter=messaging_adapter,
        configured_deployment_mode=settings.deployment_mode,
        app_version=settings.app_version,
        source_commit_sha=settings.source_commit_sha,
    )
    return LineWebhookAdapter(
        secret_store=secret_store,
        account_link_initiator=account_link_runtime.initiator,
        account_link_success_replier=messaging_adapter,
        message_processor=message_service,
    )


LINE_WEBHOOK_ERROR_MESSAGES = {
    "line_webhook_unauthorized": "無法驗證 LINE Webhook。",
    "line_webhook_payload_too_large": "LINE Webhook 內容超過允許大小。",
    "line_webhook_invalid_request": "LINE Webhook 內容格式無效。",
    "line_webhook_unavailable": "找不到可用的 LINE Webhook 設定。",
    "line_webhook_temporarily_unavailable": (
        "LINE Webhook 服務暫時無法使用，請稍後再試。"
    ),
}


_LINE_WEBHOOK_PUBLIC_ERRORS = {
    LineWebhookErrorCode.UNAUTHORIZED: (
        status.HTTP_401_UNAUTHORIZED,
        "line_webhook_unauthorized",
    ),
    LineWebhookErrorCode.PAYLOAD_TOO_LARGE: (
        status.HTTP_413_CONTENT_TOO_LARGE,
        "line_webhook_payload_too_large",
    ),
    LineWebhookErrorCode.INVALID_REQUEST: (
        status.HTTP_400_BAD_REQUEST,
        "line_webhook_invalid_request",
    ),
    LineWebhookErrorCode.UNAVAILABLE: (
        status.HTTP_404_NOT_FOUND,
        "line_webhook_unavailable",
    ),
    LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE: (
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "line_webhook_temporarily_unavailable",
    ),
}


def line_webhook_error(code: LineWebhookErrorCode) -> HTTPException:
    status_code, public_code = _LINE_WEBHOOK_PUBLIC_ERRORS[code]
    return HTTPException(
        status_code=status_code,
        detail={
            "code": public_code,
            "message": LINE_WEBHOOK_ERROR_MESSAGES[public_code],
        },
    )


@app.post("/api/v1/integrations/line/{binding_id}/webhook")
async def receive_line_webhook(
    binding_id: str,
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    adapter: Annotated[LineWebhookAdapter, Depends(get_line_webhook_adapter)],
) -> dict[str, object]:
    try:
        signature = parse_line_signature_headers(
            request.headers.getlist("x-line-signature")
        )
        raw_body = await read_bounded_line_webhook_body(
            request.stream(),
            request.headers.getlist("content-length"),
        )
        receipt = await run_in_threadpool(
            adapter.process,
            db,
            binding_id=binding_id,
            raw_body=raw_body,
            signature=signature,
        )
    except LineWebhookAdapterError as exc:
        raise line_webhook_error(exc.code) from None
    except Exception:  # noqa: BLE001 - public webhook boundary must stay secret-safe
        raise line_webhook_error(LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE) from None

    return {
        "status": "ACCEPTED",
        "processed_account_links": receipt.processed_account_links,
    }


def get_query_retrieval_provider(
    secret_store: Annotated[SecretStore, Depends(get_query_secret_store)],
) -> RetrievalAdapterProvider:
    return DifyRetrievalAdapterProvider(
        secret_store=secret_store,
        base_url=get_settings().dify_internal_url,
    )


def get_query_workflow_provider(
    secret_store: Annotated[SecretStore, Depends(get_query_secret_store)],
) -> AnswerWorkflowProvider:
    return DifyAnswerWorkflowProvider(
        secret_store=secret_store,
        base_url=get_settings().dify_internal_url,
    )


def _conversation_citation_response(
    citation: PersistedCitation,
) -> ConversationCitationResponse:
    return ConversationCitationResponse(
        citation_id=citation.citation_id,
        ordinal=citation.ordinal,
        document_id=citation.document_id,
        document_version_id=citation.document_version_id,
        source_id=citation.source_id,
        locator=citation.locator,
        display_snapshot=citation.display_snapshot,
        source_snapshot=citation.source_snapshot,
    )


def _conversation_message_response(
    message: PersistedMessage,
) -> ConversationMessageResponse:
    return ConversationMessageResponse(
        message_id=message.message_id,
        ordinal=message.ordinal,
        role=message.role,
        content=message.content,
        answer_status=(
            None if message.answer_status is None else message.answer_status.value
        ),
        trace_id=message.trace_id,
        created_at=message.created_at,
        citations=[
            _conversation_citation_response(citation) for citation in message.citations
        ],
    )


QUERY_ERROR_MESSAGES = {
    "query_target_not_found": "找不到可用的對話或知識庫。",
    "query_invalid": "查詢內容無效，請確認後重試。",
    "query_unavailable": "對話服務暫時無法使用，請稍後再試。",
}


def query_error(status_code: int, code: str) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "message": QUERY_ERROR_MESSAGES[code]},
    )


@app.post(
    "/api/v1/chat/query",
    response_model=ConversationQueryResponse,
    dependencies=[Depends(require_model_capability)],
)
def query_conversation(
    payload: ConversationQueryRequest,
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    retrieval_provider: Annotated[
        RetrievalAdapterProvider,
        Depends(get_query_retrieval_provider),
    ],
    workflow_provider: Annotated[
        AnswerWorkflowProvider,
        Depends(get_query_workflow_provider),
    ],
) -> ConversationQueryResponse:
    try:
        result = ConversationQueryService.execute(
            db,
            context=context,
            request=payload,
            retrieval_provider=retrieval_provider,
            workflow_provider=workflow_provider,
        )
    except ConversationQueryError as exc:
        if exc.code is ConversationQueryErrorCode.NOT_FOUND:
            raise query_error(
                status.HTTP_404_NOT_FOUND,
                "query_target_not_found",
            ) from exc
        if exc.code is ConversationQueryErrorCode.INVALID_REQUEST:
            raise query_error(status.HTTP_400_BAD_REQUEST, "query_invalid") from exc
        raise query_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "query_unavailable",
        ) from exc

    if result.message.answer_status is None:
        raise query_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "query_unavailable",
        )
    return ConversationQueryResponse(
        conversation_id=result.conversation_id,
        message_id=result.message.message_id,
        answer_status=result.message.answer_status.value,
        content=result.message.content,
        citations=[
            _conversation_citation_response(citation) for citation in result.citations
        ],
        trace_id=result.message.trace_id,
    )


CONVERSATION_HISTORY_ERROR_MESSAGES = {
    "conversation_not_found": "找不到可用的對話。",
    "conversation_request_invalid": "對話查詢條件無效。",
    "conversation_unavailable": "對話紀錄暫時無法使用，請稍後再試。",
}


def conversation_history_error(status_code: int, code: str) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={
            "code": code,
            "message": CONVERSATION_HISTORY_ERROR_MESSAGES[code],
        },
    )


@app.get(
    "/api/v1/conversations/{conversation_id}/messages",
    response_model=ConversationMessagesResponse,
)
def get_conversation_messages(
    conversation_id: UUID,
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    after_ordinal: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> ConversationMessagesResponse:
    try:
        page = ConversationPersistenceService.read_messages(
            db,
            context=context,
            conversation_id=conversation_id,
            after_ordinal=after_ordinal,
            limit=limit,
        )
    except ConversationPersistenceError as exc:
        if exc.code is ConversationPersistenceErrorCode.NOT_FOUND:
            raise conversation_history_error(
                status.HTTP_404_NOT_FOUND,
                "conversation_not_found",
            ) from exc
        if exc.code is ConversationPersistenceErrorCode.INVALID_REQUEST:
            raise conversation_history_error(
                status.HTTP_400_BAD_REQUEST,
                "conversation_request_invalid",
            ) from exc
        raise conversation_history_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "conversation_unavailable",
        ) from exc

    return ConversationMessagesResponse(
        conversation_id=page.conversation_id,
        messages=[_conversation_message_response(message) for message in page.messages],
        has_more=page.has_more,
        next_after_ordinal=page.next_after_ordinal,
    )


@app.post(
    "/api/v1/bootstrap/tenant",
    response_model=TenantBootstrapResponse,
    status_code=status.HTTP_201_CREATED,
)
def bootstrap_tenant(
    payload: TenantBootstrapRequest,
    external_identity: Annotated[
        ExternalIdentity, Depends(authenticate_bootstrap_identity)
    ],
    db: Annotated[Session, Depends(get_db)],
) -> TenantBootstrapResponse:
    settings = get_settings()
    result = DeploymentContextService.bootstrap_dedicated(
        db,
        payload=payload,
        external_identity=external_identity,
        configured_deployment_mode=settings.deployment_mode,
        deployment_environment=settings.deployment_environment,
        app_version=settings.app_version,
    )
    return TenantBootstrapResponse(
        tenant_id=result.tenant.tenant_id,
        deployment_id=result.deployment.deployment_id,
        instance_id=result.instance.instance_id,
        user_id=result.user.user_id,
        membership_id=result.membership.membership_id,
        role_id=result.role.role_id,
        identity_link_id=result.identity_link.identity_link_id,
    )


@app.post(
    "/api/v1/identity/tenant-admin-enrollment/claim",
    response_model=TenantAdminEnrollmentClaimResponse,
)
def claim_tenant_admin_enrollment(
    payload: TenantAdminEnrollmentClaimRequest,
    external_identity: Annotated[
        ExternalIdentity, Depends(authenticate_external_identity)
    ],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[
        TenantAdminEnrollmentService,
        Depends(get_tenant_admin_enrollment_service),
    ],
) -> TenantAdminEnrollmentClaimResponse:
    settings = get_settings()
    try:
        result = service.claim_first_interactive_admin_invitation(
            db,
            invitation_id=payload.invitation_id,
            claim_token=payload.claim_token.get_secret_value(),
            external_identity=external_identity,
            configured_deployment_mode=settings.deployment_mode,
            deployment_environment=settings.deployment_environment,
            source_commit_sha=settings.source_commit_sha or "",
        )
    except TenantAdminEnrollmentError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "TENANT_ADMIN_ENROLLMENT_REJECTED",
                "message": "Tenant Admin enrollment could not be completed.",
            },
        ) from exc
    return TenantAdminEnrollmentClaimResponse(status=result.status)


def upload_error(status_code: int, code: str) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "message": UPLOAD_ERROR_MESSAGES[code]},
    )


@app.post(
    "/api/v1/knowledge-bases/{knowledge_base_id}/documents/uploads",
    response_model=ManualUploadResponse,
    status_code=status.HTTP_201_CREATED,
)
def upload_document(
    knowledge_base_id: UUID,
    file: Annotated[UploadFile, File()],
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    file_store: Annotated[OriginalFileStore, Depends(get_original_file_store)],
    dispatcher: Annotated[
        BackgroundJobDispatcher,
        Depends(get_background_job_dispatcher),
    ],
    title: Annotated[str | None, Form()] = None,
) -> ManualUploadResponse:
    try:
        result = ManualUploadService.create(
            db,
            context=context,
            knowledge_base_id=knowledge_base_id,
            file_stream=file.file,
            original_filename=file.filename,
            title=title,
            file_store=file_store,
            max_bytes=get_settings().manual_upload_max_bytes,
            dispatcher=dispatcher,
        )
    except KnowledgeBaseNotFound as exc:
        raise upload_error(
            status.HTTP_404_NOT_FOUND, "knowledge_base_not_found"
        ) from exc
    except KnowledgeProcessingUnavailable as exc:
        raise upload_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "knowledge_processing_unavailable",
        ) from exc
    except UploadValidationError as exc:
        raise upload_error(status.HTTP_400_BAD_REQUEST, exc.code) from exc
    except OriginalAlreadyExists as exc:
        raise upload_error(status.HTTP_409_CONFLICT, "original_already_exists") from exc
    except OriginalTooLarge as exc:
        raise upload_error(status.HTTP_413_CONTENT_TOO_LARGE, "file_too_large") from exc
    except OriginalStorageUnavailable as exc:
        raise upload_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "original_storage_unavailable",
        ) from exc
    except UploadCommitFailed as exc:
        raise upload_error(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "upload_commit_failed",
        ) from exc

    return ManualUploadResponse(
        document_id=result.document_id,
        document_version_id=result.document_version_id,
        uploaded_file_id=result.uploaded_file_id,
        original_filename=result.original_filename,
        mime_type=result.mime_type,
        size_bytes=result.size_bytes,
        sha256=result.sha256,
        status=result.status,
    )


@app.post(
    "/api/v1/knowledge-bases/{knowledge_base_id}/documents/{document_id}/versions/uploads",
    response_model=ManualUploadResponse,
    status_code=status.HTTP_201_CREATED,
)
def upload_document_version(
    knowledge_base_id: UUID,
    document_id: UUID,
    file: Annotated[UploadFile, File()],
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    file_store: Annotated[OriginalFileStore, Depends(get_original_file_store)],
    dispatcher: Annotated[
        BackgroundJobDispatcher,
        Depends(get_background_job_dispatcher),
    ],
) -> ManualUploadResponse:
    try:
        result = ManualUploadService.create_version(
            db,
            context=context,
            knowledge_base_id=knowledge_base_id,
            document_id=document_id,
            file_stream=file.file,
            original_filename=file.filename,
            file_store=file_store,
            max_bytes=get_settings().manual_upload_max_bytes,
            dispatcher=dispatcher,
        )
    except ManualUploadDocumentNotFound as exc:
        raise upload_error(status.HTTP_404_NOT_FOUND, "document_not_found") from exc
    except DocumentVersionUpdateInProgress as exc:
        raise upload_error(
            status.HTTP_409_CONFLICT,
            "document_version_update_in_progress",
        ) from exc
    except KnowledgeProcessingUnavailable as exc:
        raise upload_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "knowledge_processing_unavailable",
        ) from exc
    except UploadValidationError as exc:
        raise upload_error(status.HTTP_400_BAD_REQUEST, exc.code) from exc
    except OriginalAlreadyExists as exc:
        raise upload_error(status.HTTP_409_CONFLICT, "original_already_exists") from exc
    except OriginalTooLarge as exc:
        raise upload_error(status.HTTP_413_CONTENT_TOO_LARGE, "file_too_large") from exc
    except OriginalStorageUnavailable as exc:
        raise upload_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "original_storage_unavailable",
        ) from exc
    except UploadCommitFailed as exc:
        raise upload_error(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "upload_commit_failed",
        ) from exc

    return ManualUploadResponse(
        document_id=result.document_id,
        document_version_id=result.document_version_id,
        uploaded_file_id=result.uploaded_file_id,
        original_filename=result.original_filename,
        mime_type=result.mime_type,
        size_bytes=result.size_bytes,
        sha256=result.sha256,
        status=result.status,
    )


DOCUMENT_CLEANUP_ERROR_MESSAGES = {
    "document_cleanup_reauth_required": "請重新登入，確認後再刪除文件。",
    "document_not_found": "找不到可刪除的文件。",
    "document_retention_active": "文件仍在保留期限內，無法刪除。",
    "document_cleanup_unavailable": "文件刪除服務暫時無法使用，請稍後再試。",
}


def document_cleanup_error(status_code: int, code: str) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "message": DOCUMENT_CLEANUP_ERROR_MESSAGES[code]},
    )


@app.delete(
    "/api/v1/knowledge-bases/{knowledge_base_id}/documents/{document_id}",
    response_model=DocumentCleanupResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def delete_manual_upload_document(
    knowledge_base_id: UUID,
    document_id: UUID,
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
    dispatcher: Annotated[
        BackgroundJobDispatcher,
        Depends(get_background_job_dispatcher),
    ],
    reauth_intent: Annotated[str | None, Header(alias="X-AIBox-Reauth-Intent")] = None,
    response: Response = None,
) -> DocumentCleanupResponse:
    try:
        result = ManualUploadCleanupService.request(
            db,
            context=context,
            knowledge_base_id=knowledge_base_id,
            document_id=document_id,
            dispatcher=dispatcher,
            reauth_intent_id=reauth_intent,
        )
    except DocumentCleanupReauthenticationRequired as exc:
        error = document_cleanup_error(
            status.HTTP_403_FORBIDDEN, "document_cleanup_reauth_required",
        )
        error.headers = {"X-AIBox-Reauth-Intent": str(exc.intent_id),
                         "X-Trace-ID": str(exc.intent_id), "Cache-Control": "no-store"}
        raise error from exc
    except DocumentCleanupNotFound as exc:
        raise document_cleanup_error(
            status.HTTP_404_NOT_FOUND,
            "document_not_found",
        ) from exc
    except DocumentRetentionActive as exc:
        raise document_cleanup_error(
            status.HTTP_409_CONFLICT,
            "document_retention_active",
        ) from exc
    except DocumentCleanupUnavailable as exc:
        raise document_cleanup_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "document_cleanup_unavailable",
        ) from exc

    if response is not None and result.trace_id is not None:
        response.headers["X-Trace-ID"] = result.trace_id
        response.headers["Cache-Control"] = "no-store"
    return DocumentCleanupResponse(
        document_id=result.document_id,
        status=result.status,
    )


DOCUMENT_STATUS_ERROR_MESSAGES = {
    "document_version_not_found": "找不到可用的文件版本。",
    "document_status_unavailable": "文件狀態服務暫時無法使用，請稍後再試。",
}


def document_status_error(status_code: int, code: str) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "message": DOCUMENT_STATUS_ERROR_MESSAGES[code]},
    )


@app.get(
    "/api/v1/knowledge-bases/{knowledge_base_id}/documents/{document_id}/versions/{document_version_id}",
    response_model=DocumentVersionStatusResponse,
)
def get_document_version_status(
    knowledge_base_id: UUID,
    document_id: UUID,
    document_version_id: UUID,
    context: Annotated[AIBoxIdentityContext, Depends(resolve_identity_context)],
    db: Annotated[Session, Depends(get_db)],
) -> DocumentVersionStatusResponse:
    try:
        result = DocumentStatusService.get(
            db,
            context=context,
            knowledge_base_id=knowledge_base_id,
            document_id=document_id,
            document_version_id=document_version_id,
        )
    except (DocumentVersionNotFound, DocumentVersionAccessDenied) as exc:
        raise document_status_error(
            status.HTTP_404_NOT_FOUND,
            "document_version_not_found",
        ) from exc
    except DocumentStatusUnavailable as exc:
        raise document_status_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "document_status_unavailable",
        ) from exc

    return DocumentVersionStatusResponse(
        document_id=result.document_id,
        document_version_id=result.document_version_id,
        version_number=result.version_number,
        title=result.title,
        status=result.status,
        is_active=result.is_active,
        created_at=result.created_at,
        active_from=result.active_from,
        failure_category=result.failure_category,
        message=result.message,
    )
