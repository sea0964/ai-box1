from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, RootModel, SecretStr, StrictBool, StrictInt, field_validator, model_validator
from app.reminder_service import ReminderCreate, RecurringCreate

DeploymentMode = Literal["CUSTOMER_OWNED_CLOUD_PRIVATE", "ON_SITE"]
DedicatedBootstrapDeploymentMode = DeploymentMode


class TenantBootstrapRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    tenant_name: str = Field(min_length=1, max_length=200)
    admin_display_name: str = Field(min_length=1, max_length=200)
    deployment_mode: DedicatedBootstrapDeploymentMode


class ReminderOnceRequest(ReminderCreate):
    # Missing mode is the original public ONCE contract.
    mode: Literal["ONCE"] = "ONCE"


class ReminderRecurringRequest(RecurringCreate):
    mode: Literal["DAILY", "WEEKLY", "MONTHLY", "CRON"]
    weekday: StrictInt | None = Field(default=None, ge=0, le=6)
    monthday: StrictInt | None = Field(default=None, ge=1, le=31)

    @model_validator(mode="after")
    def closed_mode_shape(self):
        fields = {
            "DAILY": {"local_time"},
            "WEEKLY": {"local_time", "weekday"},
            "MONTHLY": {"local_time", "monthday"},
            "CRON": {"cron_expression"},
        }[self.mode]
        if self.model_fields_set - {"reminder_text", "timezone", "mode"} - fields:
            raise ValueError("排程包含不適用的欄位")
        if any(getattr(self, name) is None for name in fields):
            raise ValueError("請填寫此模式必要的排程欄位")
        # Calendar, IANA admission and due computation remain service authority.
        return self


ReminderCreateRequest = ReminderOnceRequest | ReminderRecurringRequest


class ReminderEnabledRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool


class ReminderResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    reminder_id: UUID
    reminder_text: str
    timezone: str
    scheduled_for: datetime
    status: Literal["SCHEDULED", "COMPLETED"]
    created_at: datetime
    updated_at: datetime
    mode: Literal["ONCE", "DAILY", "WEEKLY", "MONTHLY", "CRON"] = "ONCE"
    local_time: str | None = None
    weekday: int | None = None
    monthday: int | None = None
    cron_expression: str | None = None
    next_run_at: datetime | None = None
    enabled: bool = True


class ReminderRunResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    run_id: UUID
    reminder_id: UUID
    trigger: Literal["SCHEDULED", "MANUAL"]
    status: Literal["PENDING", "SUCCEEDED", "FAILED"]
    scheduled_for: datetime
    started_at: datetime | None
    finished_at: datetime | None
    execution_attempt: int
    error_code: str | None


class TenantBootstrapResponse(BaseModel):
    tenant_id: UUID
    deployment_id: UUID
    instance_id: UUID
    user_id: UUID
    membership_id: UUID
    role_id: UUID
    identity_link_id: UUID


class TenantAdminEnrollmentClaimRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    invitation_id: UUID
    claim_token: SecretStr = Field(
        min_length=1,
        max_length=4096,
        json_schema_extra={"writeOnly": True},
    )


class TenantAdminEnrollmentClaimResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["ENROLLED"] = "ENROLLED"


class VersionResponse(BaseModel):
    app_name: str
    version: str
    environment: str
    deployment_mode: DeploymentMode


class CurrentUserResponse(BaseModel):
    user_id: UUID
    display_name: str
    tenant_id: UUID
    membership_id: UUID
    membership_status: str
    department_id: UUID | None
    roles: list[str]
    identity_provider: str
    authentication_assurance: str


class LineIdentityLinkStatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    linked: bool


class CurrentTenantResponse(BaseModel):
    tenant_id: UUID
    name: str
    status: str


class CurrentKnowledgeBaseResponse(BaseModel):
    knowledge_base_id: UUID
    name: str
    status: Literal["ACTIVE"]


class ModelProviderConfigurationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_url: str = Field(min_length=1, max_length=2048)
    model_name: str = Field(min_length=1, max_length=128)
    endpoint_model_name: str | None = Field(default=None, min_length=1, max_length=128)
    runtime_profile: Literal["STRICT", "MIMO_OFFICIAL_THINKING_DISABLED"] | None = None
    context_size: int = Field(ge=1, le=2_000_000)
    max_output_tokens: int = Field(ge=1, le=2_000_000)
    api_key: SecretStr | None = Field(
        default=None,
        min_length=1,
        max_length=4096,
        json_schema_extra={"writeOnly": True},
    )


class ModelProviderConfigurationResponse(BaseModel):
    provider: Literal["OPENAI_COMPATIBLE"] = "OPENAI_COMPATIBLE"
    configured: bool
    base_url: str | None = None
    model_name: str | None = None
    endpoint_model_name: str | None = None
    runtime_profile: Literal["STRICT", "MIMO_OFFICIAL_THINKING_DISABLED"] | None = None
    context_size: int | None = None
    max_output_tokens: int | None = None
    api_key_configured: bool
    pending_change: bool
    runtime_status: Literal["UNVERIFIED", "PENDING", "VALID", "FAILED"]
    last_operation: str | None = None
    last_error_code: str | None = None
    last_validated_at: datetime | None = None


class ModelProviderOperationResponse(BaseModel):
    status: Literal["QUEUED"] = "QUEUED"
    operation_id: UUID


class GoogleDriveSourceConfigurationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    knowledge_base_id: UUID
    selected_folder_id: str = Field(
        min_length=1,
        max_length=255,
        pattern=r"^[A-Za-z0-9_-]+$",
    )
    authorized_user_oauth: SecretStr = Field(
        min_length=1,
        max_length=16_384,
        json_schema_extra={"writeOnly": True},
    )


class GoogleDriveSourceConfigurationResponse(BaseModel):
    configured: bool
    source_id: UUID | None = None
    knowledge_base_id: UUID | None = None
    source_type: Literal["GOOGLE_DRIVE"] = "GOOGLE_DRIVE"
    source_name: Literal["Google Drive"] = "Google Drive"
    selected_folder_id: str | None = None
    credential_configured: bool
    sync_status: Literal[
        "NOT_CONFIGURED", "NEVER_SYNCED", "HEALTHY", "DEGRADED", "AUTH_REQUIRED"
    ]
    freshness_status: Literal["UNKNOWN", "CURRENT", "STALE"] = "UNKNOWN"
    sync_generation: int = Field(default=0, ge=0)
    last_successful_sync_at: datetime | None = None
    last_error_code: str | None = Field(default=None, max_length=96)


class GoogleDriveSyncOperationResponse(BaseModel):
    status: Literal["QUEUED"] = "QUEUED"


class GoogleDriveOAuthStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    selected_folder_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
        pattern=r"^[A-Za-z0-9_-]+$",
    )


class GoogleDriveOAuthStartResponse(BaseModel):
    authorization_url: str = Field(min_length=1, max_length=4096)


class GoogleDriveSourceReauthorizationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    authorized_user_oauth: SecretStr = Field(
        min_length=1,
        max_length=16_384,
        json_schema_extra={"writeOnly": True},
    )


class NasSmbSourceConfigurationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    knowledge_base_id: UUID
    password: SecretStr = Field(
        min_length=1,
        max_length=4096,
        json_schema_extra={"writeOnly": True},
    )

    @field_validator("password")
    @classmethod
    def validate_password(cls, value: SecretStr) -> SecretStr:
        if any(
            character in value.get_secret_value()
            for character in ("\n", "\r", "\x00")
        ):
            raise ValueError("password cannot contain credential-file delimiters")
        return value


class NasSmbSourceConfigurationResponse(BaseModel):
    configured: bool
    source_id: UUID | None = None
    knowledge_base_id: UUID | None = None
    source_type: Literal["NAS_SMB"] = "NAS_SMB"
    source_name: Literal["NAS / SMB"] = "NAS / SMB"
    scope_kind: Literal["SMB_SHARE"] = "SMB_SHARE"
    credential_configured: bool
    sync_status: Literal[
        "NOT_CONFIGURED", "NEVER_SYNCED", "HEALTHY", "DEGRADED", "AUTH_REQUIRED"
    ]
    freshness_status: Literal["UNKNOWN", "CURRENT", "STALE"] = "UNKNOWN"
    sync_generation: int = Field(default=0, ge=0)
    last_successful_sync_at: datetime | None = None
    last_error_code: str | None = Field(default=None, max_length=96)


class NasSmbSyncOperationResponse(BaseModel):
    status: Literal["QUEUED"] = "QUEUED"


class NasSmbAclSubject(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subject_type: Literal["MEMBERSHIP", "DEPARTMENT", "ROLE"]
    subject_id: UUID


class NasSmbAclVersionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=0, strict=True)


class NasSmbAclDraftRequest(NasSmbAclVersionRequest):
    subjects: list[NasSmbAclSubject] = Field(max_length=100)

    @field_validator("subjects")
    @classmethod
    def unique_subjects(cls, value):
        if len({(s.subject_type, s.subject_id) for s in value}) != len(value):
            raise ValueError("duplicate subjects")
        return value


class NasSmbAclActivateRequest(NasSmbAclVersionRequest):
    legacy_resolution: Literal["NONE", "SUPERSEDE_ALL_CURRENT_SOURCE_DOCUMENT_ACLS"] = "NONE"


class NasSmbAclPolicyView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    policy_id: UUID
    policy_version: int
    status: Literal["DRAFT", "ACTIVE", "SUPERSEDED", "REVOKED"]
    subjects: list[NasSmbAclSubject]


class NasSmbAclCatalogEntry(NasSmbAclSubject):
    display_name: str


class NasSmbAclPolicyResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_id: UUID
    expected_version: int
    effective: NasSmbAclPolicyView | None
    draft: NasSmbAclPolicyView | None
    legacy_unclassified_grant_count: int
    requires_legacy_resolution: bool
    catalog: list[NasSmbAclCatalogEntry]
    catalog_truncated: bool = False


class ComplianceStatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile: Literal["STANDARD", "TW_GOV_ELIGIBLE"]
    policy_version: str | None
    validation_status: Literal[
        "NOT_APPLICABLE", "VALID", "INVALID", "INSUFFICIENT_EVIDENCE"
    ]
    reason_codes: list[str]
    validated_at: datetime


class ManualUploadResponse(BaseModel):
    document_id: UUID
    document_version_id: UUID
    uploaded_file_id: UUID
    original_filename: str
    mime_type: str
    size_bytes: int
    sha256: str
    status: Literal["PROCESSING"]


class DocumentVersionStatusResponse(BaseModel):
    document_id: UUID
    document_version_id: UUID
    version_number: int
    title: str
    status: Literal["PROCESSING", "READY", "FAILED"]
    is_active: bool
    created_at: datetime
    active_from: datetime | None
    failure_category: (
        Literal[
            "DOCUMENT_UNREADABLE",
            "PROCESSING_UNAVAILABLE",
            "PROCESSING_FAILED",
        ]
        | None
    )
    message: str


class DocumentCleanupResponse(BaseModel):
    document_id: UUID
    status: Literal["DELETING", "DELETED"]


ConversationAnswerStatus = Literal[
    "ANSWERED",
    "PARTIAL",
    "UNVERIFIED",
    "NO_SOURCE",
    "TOOL_FAILED",
    "DENIED",
    "UNANSWERED",
]


class ConversationCitationResponse(BaseModel):
    citation_id: UUID
    ordinal: int
    document_id: UUID
    document_version_id: UUID
    source_id: UUID | None
    locator: dict[str, object]
    display_snapshot: dict[str, object]
    source_snapshot: dict[str, object]


class ConversationMessageResponse(BaseModel):
    message_id: UUID
    ordinal: int
    role: Literal["USER", "ASSISTANT"]
    content: str
    answer_status: ConversationAnswerStatus | None
    trace_id: str
    created_at: datetime
    citations: list[ConversationCitationResponse]


class ConversationQueryResponse(BaseModel):
    conversation_id: UUID
    message_id: UUID
    answer_status: ConversationAnswerStatus
    content: str
    citations: list[ConversationCitationResponse]
    trace_id: str


class ConversationMessagesResponse(BaseModel):
    conversation_id: UUID
    messages: list[ConversationMessageResponse]
    has_more: bool
    next_after_ordinal: int | None


class LineAccountLinkCapabilityResponse(BaseModel):
    status: Literal[
        "HANDOFF_PRIMITIVE_READY",
        "DISABLED_READY",
        "RECOVERY_FENCED",
        "KEY_CACHE_UNAVAILABLE",
    ]


class LineAccountLinkBootstrapResponse(BaseModel):
    status: Literal["BOOTSTRAPPED"]
    flow_id: str = Field(
        min_length=22,
        max_length=22,
        pattern=r"^[A-Za-z0-9_-]{22}$",
    )


_LINE_ACCOUNT_LINK_UTC_SECOND = (
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$"
)
_LINE_ACCOUNT_LINK_UTC_MICROSECOND = (
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z$"
)


class LineAccountLinkInspectV1Response(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["READY"]
    expires_at: str = Field(pattern=_LINE_ACCOUNT_LINK_UTC_SECOND)


class LineAccountLinkInspectV2Response(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal["V2"]
    status: Literal[
        "READY", "ISSUING", "WAITING_LINE", "COMPLETED", "CANCELLED",
        "EXPIRED", "PROVIDER_REJECTED", "UNKNOWN", "UNAVAILABLE",
    ]
    server_time: str = Field(pattern=_LINE_ACCOUNT_LINK_UTC_MICROSECOND)
    deadline_kind: Literal[
        "HUMAN", "PROVIDER_COMPLETION", "RESULT_ACCESS", "NONE"
    ]
    expires_at: str | None = Field(pattern=_LINE_ACCOUNT_LINK_UTC_MICROSECOND)
    can_confirm: bool
    can_cancel: bool
    can_redirect: bool


class LineAccountLinkInspectResponse(
    RootModel[LineAccountLinkInspectV1Response | LineAccountLinkInspectV2Response]
):
    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema, handler):
        schema = handler(core_schema)
        alternatives = schema.pop("anyOf", None)
        if alternatives is not None:
            schema["oneOf"] = alternatives
        return schema


class LineAccountLinkPublicErrorDetail(BaseModel):
    code: str
    message: str


class LineAccountLinkPublicErrorResponse(BaseModel):
    detail: LineAccountLinkPublicErrorDetail


class RestoreTestEvidenceResponse(BaseModel):
    evidence_record_id: UUID
    restore_test_id: UUID
    status: Literal["RECORDED"]
    replayed: bool
