from __future__ import annotations

import uuid
from datetime import date, datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Computed,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    String,
    Table,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


secret_records = Table(
    "secret_records",
    Base.metadata,
    Column("secret_id", UUID(as_uuid=True), primary_key=True),
    Column(
        "tenant_id",
        UUID(as_uuid=True),
        ForeignKey("tenants.tenant_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("secret_type", String(96), nullable=False),
    Column("status", String(32), nullable=False, index=True),
    Column("key_version", String(32), nullable=False),
    Column("ciphertext", LargeBinary, nullable=False),
    Column("data_nonce", LargeBinary, nullable=False),
    Column("wrapped_dek", LargeBinary, nullable=False),
    Column("wrap_nonce", LargeBinary, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint(
        "tenant_id",
        "secret_id",
        name="uq_secret_records_tenant_secret",
    ),
)


class Tenant(Base):
    __tablename__ = "tenants"

    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="ACTIVE")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)


class Deployment(Base):
    __tablename__ = "deployments"
    __table_args__ = (
        UniqueConstraint("tenant_id", "deployment_id", name="uq_deployments_tenant_deployment"),
    )

    deployment_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.tenant_id", ondelete="CASCADE"), nullable=False
    )
    deployment_mode: Mapped[str] = mapped_column(String(64), nullable=False)
    compliance_profile: Mapped[str] = mapped_column(
        String(32), nullable=False, default="STANDARD", server_default="STANDARD"
    )
    compliance_policy_version: Mapped[str | None] = mapped_column(String(96), nullable=True)
    environment: Mapped[str] = mapped_column(String(32), nullable=False, default="PRODUCTION")
    lifecycle_status: Mapped[str] = mapped_column(String(32), nullable=False, default="PROVISIONING")
    health_status: Mapped[str] = mapped_column(String(32), nullable=False, default="UNKNOWN")
    platform_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)


class BackupRun(Base):
    """Plan-Item: PILOT-RC; authoritative backup fact, not a health cache."""
    __tablename__ = "backup_runs"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "deployment_id"],
                             ["deployments.tenant_id", "deployments.deployment_id"],
                             name="fk_backup_run_tenant_deployment"),
        CheckConstraint("backup_type = 'AUTHORITATIVE'", name="ck_backup_run_type"),
        CheckConstraint("status IN ('RUNNING','SUCCEEDED','FAILED')", name="ck_backup_run_status"),
        CheckConstraint("integrity_check_status IN ('PENDING','PASSED','FAILED')", name="ck_backup_run_integrity"),
        CheckConstraint("encryption_status IN ('PENDING','VERIFIED','FAILED')", name="ck_backup_run_encryption"),
        CheckConstraint("size_bytes IS NULL OR size_bytes >= 0", name="ck_backup_run_size"),
        CheckConstraint("finished_at IS NULL OR finished_at >= started_at", name="ck_backup_run_time"),
        CheckConstraint("restore_point_id IS NULL OR restore_point_id ~ '^[0-9a-f]{64}$'", name="ck_backup_run_snapshot"),
        CheckConstraint("terminal_digest IS NULL OR terminal_digest ~ '^[0-9a-f]{64}$'", name="ck_backup_run_digest"),
        CheckConstraint("source_commit_sha ~ '^[0-9a-f]{40}$' AND length(release) > 0", name="ck_backup_run_release"),
        CheckConstraint("(status = 'RUNNING' AND finished_at IS NULL AND restore_point_id IS NULL AND size_bytes IS NULL AND error_class IS NULL AND error_code IS NULL AND terminal_digest IS NULL AND integrity_check_status = 'PENDING' AND encryption_status = 'PENDING') OR (status = 'SUCCEEDED' AND finished_at IS NOT NULL AND restore_point_id IS NOT NULL AND terminal_digest IS NOT NULL AND integrity_check_status = 'PASSED' AND encryption_status = 'VERIFIED' AND error_class IS NULL AND error_code IS NULL) OR (status = 'FAILED' AND finished_at IS NOT NULL AND terminal_digest IS NOT NULL AND error_class IS NOT NULL AND error_code IS NOT NULL AND ((error_class = 'EXECUTION' AND error_code IN ('DUMP_FAILED','SNAPSHOT_FAILED','OPERATOR_FAILED')) OR (error_class = 'INTEGRITY' AND error_code = 'INTEGRITY_FAILED') OR (error_class = 'INTERRUPTED' AND error_code = 'INTERRUPTED')))", name="ck_backup_run_shape"),
    )
    backup_run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    deployment_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    target_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    backup_type: Mapped[str] = mapped_column(String(32), nullable=False)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    restore_point_id: Mapped[str | None] = mapped_column(String(64))
    integrity_check_status: Mapped[str] = mapped_column(String(32), nullable=False)
    encryption_status: Mapped[str] = mapped_column(String(32), nullable=False)
    error_class: Mapped[str | None] = mapped_column(String(32))
    error_code: Mapped[str | None] = mapped_column(String(64))
    source_commit_sha: Mapped[str] = mapped_column(String(40), nullable=False)
    release: Mapped[str] = mapped_column(Text, nullable=False)
    terminal_digest: Mapped[str | None] = mapped_column(String(64))


class ModelProviderComplianceMetadata(Base):
    __tablename__ = "model_provider_compliance_metadata"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "deployment_id"],
            ["deployments.tenant_id", "deployments.deployment_id"],
            name="fk_model_provider_compliance_tenant_deployment",
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "tenant_id", "deployment_id", "provider_type", "model_ref",
            name="uq_model_provider_compliance_identity",
        ),
        CheckConstraint(
            "provider_ownership_assessment IN ('ELIGIBLE','INELIGIBLE','UNKNOWN')",
            name="ck_model_provider_compliance_provider_ownership",
        ),
        CheckConstraint(
            "collaborator_ownership_assessment IN ('ELIGIBLE','INELIGIBLE','UNKNOWN')",
            name="ck_model_provider_compliance_collaborator_ownership",
        ),
        CheckConstraint(
            "(dr_region IS NULL AND dr_jurisdiction IS NULL) OR "
            "(dr_region IS NOT NULL AND dr_jurisdiction IS NOT NULL)",
            name="ck_model_provider_compliance_dr_pair",
        ),
    )

    provider_metadata_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, index=True)
    deployment_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, index=True)
    provider_type: Mapped[str] = mapped_column(String(96), nullable=False)
    model_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    origin: Mapped[str] = mapped_column(String(32), nullable=False)
    model_origin: Mapped[str] = mapped_column(String(32), nullable=False)
    processing_region: Mapped[str] = mapped_column(String(96), nullable=False)
    processing_jurisdiction: Mapped[str] = mapped_column(String(32), nullable=False)
    storage_region: Mapped[str] = mapped_column(String(96), nullable=False)
    storage_jurisdiction: Mapped[str] = mapped_column(String(32), nullable=False)
    dr_region: Mapped[str | None] = mapped_column(String(96), nullable=True)
    dr_jurisdiction: Mapped[str | None] = mapped_column(String(32), nullable=True)
    eligible_tw_gov: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    evidence_version: Mapped[str] = mapped_column(String(96), nullable=False)
    evidence_ref: Mapped[str] = mapped_column(String(512), nullable=False)
    evidence_verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    provider_ownership_evidence_ref: Mapped[str | None] = mapped_column(String(512), nullable=True)
    provider_ownership_assessment: Mapped[str] = mapped_column(String(32), nullable=False)
    collaborator_ownership_evidence_refs: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    collaborator_ownership_assessment: Mapped[str] = mapped_column(String(32), nullable=False)
    system_log_audit_evidence_ref: Mapped[str | None] = mapped_column(String(512), nullable=True)
    cloud_sla_evidence_ref: Mapped[str | None] = mapped_column(String(512), nullable=True)
    rpo_evidence_ref: Mapped[str | None] = mapped_column(String(512), nullable=True)
    data_use_terms_evidence_ref: Mapped[str | None] = mapped_column(String(512), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)


class ComplianceEvidenceRecord(Base):
    __tablename__ = "compliance_evidence_records"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "deployment_id"],
            ["deployments.tenant_id", "deployments.deployment_id"],
            name="fk_compliance_evidence_tenant_deployment",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "evidence_type IN ('THIRD_PARTY_SECURITY_ASSESSMENT',"
            "'CUSTOMER_DATA_EXPORT','USAGE_EVIDENCE','RESTORE_TEST')",
            name="ck_compliance_evidence_type",
        ),
        CheckConstraint(
            "source_commit_sha ~ '^[0-9a-f]{40}([0-9a-f]{24})?$'",
            name="ck_compliance_evidence_source_commit_sha",
        ),
        CheckConstraint(
            "artifact_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_compliance_evidence_artifact_sha256",
        ),
        CheckConstraint(
            "(evidence_type = 'THIRD_PARTY_SECURITY_ASSESSMENT' AND "
            "assessment_assessor IS NOT NULL AND length(trim(assessment_assessor)) BETWEEN 1 AND 255 AND "
            "assessment_scope IS NOT NULL AND length(trim(assessment_scope)) BETWEEN 1 AND 512 AND "
            "assessment_status IN ('PASSED','FAILED','UNKNOWN')) OR "
            "(evidence_type <> 'THIRD_PARTY_SECURITY_ASSESSMENT' AND "
            "assessment_assessor IS NULL AND assessment_scope IS NULL AND assessment_status IS NULL)",
            name="ck_compliance_evidence_assessment_shape",
        ),
    )

    evidence_record_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, index=True)
    deployment_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, index=True)
    evidence_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    policy_version: Mapped[str] = mapped_column(String(96), nullable=False)
    source_commit_sha: Mapped[str] = mapped_column(String(64), nullable=False)
    release_version: Mapped[str] = mapped_column(String(64), nullable=False)
    artifact_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    evidence_ref: Mapped[str] = mapped_column(String(512), nullable=False)
    evidence_date: Mapped[date] = mapped_column(Date, nullable=False)
    valid_until: Mapped[date | None] = mapped_column(Date, nullable=True)
    assessment_assessor: Mapped[str | None] = mapped_column(String(255), nullable=True)
    assessment_scope: Mapped[str | None] = mapped_column(String(512), nullable=True)
    assessment_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class Instance(Base):
    __tablename__ = "instances"
    __table_args__ = (
        UniqueConstraint("tenant_id", "instance_id", name="uq_instances_tenant_instance"),
        ForeignKeyConstraint(
            ["tenant_id", "deployment_id"],
            ["deployments.tenant_id", "deployments.deployment_id"],
            name="fk_instances_tenant_deployment",
            ondelete="CASCADE",
        ),
    )

    instance_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    deployment_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    instance_type: Mapped[str] = mapped_column(String(32), nullable=False, default="PRIMARY")
    hostname: Mapped[str | None] = mapped_column(String(255), nullable=True)
    runtime_role: Mapped[str] = mapped_column(String(64), nullable=False, default="PRIMARY")
    lifecycle_status: Mapped[str] = mapped_column(String(32), nullable=False, default="ACTIVE")
    health_status: Mapped[str] = mapped_column(String(32), nullable=False, default="UNKNOWN")
    gateway_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    external_resource_ref: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)


class User(Base):
    __tablename__ = "users"

    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    primary_display_name: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="ACTIVE")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)


class ReminderSchedule(Base):
    __tablename__ = "reminder_schedules"
    __table_args__ = (
        UniqueConstraint("tenant_id", "reminder_id", name="uq_reminder_tenant_id"),
        ForeignKeyConstraint(["tenant_id", "owner_membership_id"], ["tenant_memberships.tenant_id", "tenant_memberships.membership_id"], name="fk_reminder_tenant_owner"),
        CheckConstraint("status IN ('SCHEDULED','COMPLETED')", name="ck_reminder_status"),
        CheckConstraint(
            "(mode = 'ONCE' AND local_time IS NULL AND weekday IS NULL AND monthday IS NULL AND cron_expression IS NULL) OR "
            "(mode = 'DAILY' AND local_time IS NOT NULL AND weekday IS NULL AND monthday IS NULL AND cron_expression IS NULL) OR "
            "(mode = 'WEEKLY' AND local_time IS NOT NULL AND weekday IS NOT NULL AND weekday BETWEEN 0 AND 6 AND monthday IS NULL AND cron_expression IS NULL) OR "
            "(mode = 'MONTHLY' AND local_time IS NOT NULL AND weekday IS NULL AND monthday IS NOT NULL AND monthday BETWEEN 1 AND 31 AND cron_expression IS NULL) OR "
            "(mode = 'CRON' AND local_time IS NULL AND weekday IS NULL AND monthday IS NULL AND cron_expression IS NOT NULL)",
            name="ck_reminder_recurrence_shape",
        ),
    )
    reminder_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    owner_membership_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    reminder_text: Mapped[str] = mapped_column(Text, nullable=False)
    timezone: Mapped[str] = mapped_column(String(128), nullable=False, default="Asia/Taipei")
    scheduled_for: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="ONCE", server_default="ONCE")
    local_time: Mapped[str | None] = mapped_column(String(5))
    weekday: Mapped[int | None] = mapped_column(Integer)
    monthday: Mapped[int | None] = mapped_column(Integer)
    cron_expression: Mapped[str | None] = mapped_column(String(256))
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="SCHEDULED")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)


class ReminderRun(Base):
    __tablename__ = "reminder_runs"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "reminder_id"], ["reminder_schedules.tenant_id", "reminder_schedules.reminder_id"], name="fk_reminder_run_tenant_schedule"),
        UniqueConstraint("tenant_id", "idempotency_key", name="uq_reminder_run_tenant_key"),
        CheckConstraint("trigger IN ('SCHEDULED','MANUAL')", name="ck_reminder_run_trigger"),
        CheckConstraint("status IN ('PENDING','SUCCEEDED','FAILED')", name="ck_reminder_run_status"),
        CheckConstraint("push_reserved_attempt_count BETWEEN 0 AND 3", name="ck_reminder_push_reserved_count"),
        CheckConstraint("jsonb_typeof(push_attempt_history) = 'array' AND jsonb_array_length(push_attempt_history) <= 3", name="ck_reminder_push_history_bound"),
        CheckConstraint("(push_claim_token IS NULL) = (push_claim_expires_at IS NULL)", name="ck_reminder_push_claim_pair"),
        Index("uq_reminder_run_scheduled_occurrence", "tenant_id", "reminder_id", "scheduled_for",
              unique=True, postgresql_where=text("trigger = 'SCHEDULED'")),
    )
    run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    reminder_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    trigger: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="PENDING")
    idempotency_key: Mapped[str] = mapped_column(String(160), nullable=False)
    scheduled_for: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    execution_attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    error_code: Mapped[str | None] = mapped_column(String(96))
    push_action_facts: Mapped[dict | None] = mapped_column(JSONB)
    push_claim_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    push_claim_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    push_next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    push_reserved_attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    push_first_reserved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    push_attempt_history: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)


class Department(Base):
    __tablename__ = "departments"
    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_departments_tenant_name"),
        UniqueConstraint("tenant_id", "department_id", name="uq_departments_tenant_department"),
    )

    department_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.tenant_id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="ACTIVE")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class Role(Base):
    __tablename__ = "roles"
    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_roles_tenant_name"),
        UniqueConstraint("tenant_id", "role_id", name="uq_roles_tenant_role"),
    )

    role_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.tenant_id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="ACTIVE")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class TenantMembership(Base):
    __tablename__ = "tenant_memberships"
    __table_args__ = (
        UniqueConstraint("tenant_id", "user_id", name="uq_membership_tenant_user"),
        UniqueConstraint("tenant_id", "membership_id", name="uq_memberships_tenant_membership"),
        UniqueConstraint(
            "tenant_id",
            "membership_id",
            "user_id",
            name="uq_memberships_tenant_membership_user",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "department_id"],
            ["departments.tenant_id", "departments.department_id"],
            name="fk_memberships_tenant_department",
        ),
    )

    membership_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.tenant_id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False
    )
    department_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    membership_status: Mapped[str] = mapped_column(String(32), nullable=False, default="ACTIVE")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)


class MembershipRole(Base):
    __tablename__ = "membership_roles"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "membership_id"],
            ["tenant_memberships.tenant_id", "tenant_memberships.membership_id"],
            name="fk_membership_roles_tenant_membership",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "role_id"],
            ["roles.tenant_id", "roles.role_id"],
            name="fk_membership_roles_tenant_role",
            ondelete="CASCADE",
        ),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    membership_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    role_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)


class IdentityLink(Base):
    __tablename__ = "identity_links"
    __table_args__ = (
        UniqueConstraint("provider", "issuer", "provider_subject", name="uq_identity_provider_subject"),
        UniqueConstraint(
            "user_id",
            "identity_link_id",
            name="uq_identity_links_user_link",
        ),
        UniqueConstraint(
            "identity_link_id", "provider",
            name="uq_identity_links_link_provider",
        ),
    )

    identity_link_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    issuer: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    provider_subject: Mapped[str] = mapped_column(String(255), nullable=False)
    provider_tenant_or_org_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    assurance_capability: Mapped[str] = mapped_column(String(32), nullable=False, default="STANDARD")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="ACTIVE")
    linked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    metadata_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)


class LineChannelBinding(Base):
    __tablename__ = "line_channel_bindings"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "binding_id",
            name="uq_line_channel_bindings_tenant_binding",
        ),
        UniqueConstraint(
            "line_provider_id",
            "line_channel_id",
            name="uq_line_channel_bindings_provider_channel",
        ),
        UniqueConstraint(
            "line_destination",
            name="uq_line_channel_bindings_destination",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "channel_secret_ref"],
            ["secret_records.tenant_id", "secret_records.secret_id"],
            name="fk_line_channel_bindings_tenant_secret",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "channel_access_token_ref"],
            ["secret_records.tenant_id", "secret_records.secret_id"],
            name="fk_line_channel_bindings_tenant_access_token",
        ),
        CheckConstraint(
            "status IN ('PROVISIONING', 'ACTIVE', 'FAILED', 'RETIRED')",
            name="ck_line_channel_bindings_status",
        ),
        CheckConstraint(
            "length(btrim(line_provider_id)) > 0 "
            "AND length(btrim(line_channel_id)) > 0",
            name="ck_line_channel_bindings_identifiers_nonempty",
        ),
        CheckConstraint(
            "line_destination ~ '^U[0-9a-f]{32}$'",
            name="ck_line_channel_bindings_destination",
        ),
        CheckConstraint(
            "channel_secret_ref IS NULL OR channel_access_token_ref IS NULL "
            "OR channel_secret_ref <> channel_access_token_ref",
            name="ck_line_channel_bindings_credentials_distinct",
        ),
        CheckConstraint(
            "status <> 'ACTIVE' OR "
            "(channel_secret_ref IS NOT NULL "
            "AND channel_access_token_ref IS NOT NULL "
            "AND last_validated_at IS NOT NULL)",
            name="ck_line_channel_bindings_active_complete",
        ),
        CheckConstraint(
            "status <> 'FAILED' OR last_error IS NOT NULL",
            name="ck_line_channel_bindings_failed_error",
        ),
        CheckConstraint(
            "last_error IS NULL OR "
            "last_error ~ '^[A-Z][A-Z0-9_]*(?::[A-Z][A-Z0-9_]*)*$'",
            name="ck_line_channel_bindings_error_code",
        ),
        Index(
            "ix_line_channel_bindings_tenant_status",
            "tenant_id",
            "status",
        ),
    )

    binding_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "tenants.tenant_id",
            name="fk_line_channel_bindings_tenant",
            ondelete="CASCADE",
        ),
        nullable=False,
    )
    line_provider_id: Mapped[str] = mapped_column(String(255), nullable=False)
    line_channel_id: Mapped[str] = mapped_column(String(255), nullable=False)
    line_destination: Mapped[str] = mapped_column(String(33), nullable=False)
    channel_secret_ref: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    channel_access_token_ref: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="PROVISIONING"
    )
    last_validated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error: Mapped[str | None] = mapped_column(String(160), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class LineAccountLinkSession(Base):
    __tablename__ = "line_account_link_sessions"
    __table_args__ = (
        UniqueConstraint(
            "nonce_digest",
            name="uq_line_link_sessions_nonce_digest",
        ),
        UniqueConstraint(
            "tenant_id",
            "binding_id",
            "user_id",
            "membership_id",
            "link_session_id",
            name="uq_line_link_sessions_intent_relation",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "binding_id"],
            [
                "line_channel_bindings.tenant_id",
                "line_channel_bindings.binding_id",
            ],
            name="fk_line_link_sessions_tenant_binding",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "membership_id", "user_id"],
            [
                "tenant_memberships.tenant_id",
                "tenant_memberships.membership_id",
                "tenant_memberships.user_id",
            ],
            name="fk_line_link_sessions_tenant_membership_user",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["identity_link_id"],
            ["identity_links.identity_link_id"],
            name="fk_line_link_sessions_identity_link",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "status IN ('PENDING', 'CONSUMED', 'FAILED', 'EXPIRED')",
            name="ck_line_link_sessions_status",
        ),
        CheckConstraint(
            "nonce_digest ~ '^[0-9a-f]{64}$'",
            name="ck_line_link_sessions_nonce_digest",
        ),
        CheckConstraint(
            "expires_at > created_at "
            "AND expires_at <= created_at + interval '15 minutes'",
            name="ck_line_link_sessions_expiry_window",
        ),
        CheckConstraint(
            "completed_at IS NULL OR "
            "(completed_at >= created_at "
            "AND (status <> 'CONSUMED' OR completed_at <= expires_at))",
            name="ck_line_link_sessions_completion_window",
        ),
        CheckConstraint(
            "(status = 'PENDING' AND completed_at IS NULL "
            "AND identity_link_id IS NULL) "
            "OR (status = 'CONSUMED' AND completed_at IS NOT NULL "
            "AND identity_link_id IS NOT NULL) "
            "OR (status IN ('FAILED', 'EXPIRED') "
            "AND completed_at IS NOT NULL AND identity_link_id IS NULL)",
            name="ck_line_link_sessions_state_shape",
        ),
        CheckConstraint(
            "handoff_digest IS NULL OR "
            "handoff_digest ~ '^[0-9a-f]{64}$'",
            name="ck_line_link_sessions_handoff_digest",
        ),
        CheckConstraint(
            "status <> 'PENDING' OR handoff_digest IS NOT NULL",
            name="ck_line_link_sessions_pending_handoff",
        ),
        CheckConstraint(
            "redirect_committed_at IS NULL OR handoff_digest IS NOT NULL",
            name="ck_line_link_sessions_redirect_requires_handoff",
        ),
        CheckConstraint(
            "redirect_committed_at IS NULL OR "
            "(redirect_committed_at >= created_at "
            "AND redirect_committed_at <= expires_at)",
            name="ck_line_link_sessions_redirect_window",
        ),
        CheckConstraint(
            "handoff_digest IS NULL "
            "OR status IN ('PENDING', 'EXPIRED') "
            "OR redirect_committed_at IS NOT NULL",
            name="ck_line_link_sessions_handoff_terminal_authorized",
        ),
        CheckConstraint(
            "handoff_digest IS NULL "
            "OR status NOT IN ('CONSUMED', 'FAILED') "
            "OR (redirect_committed_at IS NOT NULL "
            "AND completed_at IS NOT NULL "
            "AND redirect_committed_at <= completed_at)",
            name="ck_line_link_sessions_handoff_terminal_commit",
        ),
        Index(
            "uq_line_link_sessions_one_pending",
            "tenant_id",
            "binding_id",
            "membership_id",
            unique=True,
            postgresql_where=text("status = 'PENDING'"),
        ),
        Index(
            "uq_line_link_sessions_handoff_digest",
            "handoff_digest",
            unique=True,
            postgresql_where=text("handoff_digest IS NOT NULL"),
        ),
        Index(
            "ix_line_link_sessions_expiry",
            "expires_at",
        ),
    )

    link_session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    binding_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    membership_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    nonce_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    handoff_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="PENDING"
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    redirect_committed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    identity_link_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class LineAccountLinkIntent(Base):
    __tablename__ = "line_account_link_intents"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "binding_id"],
            [
                "line_channel_bindings.tenant_id",
                "line_channel_bindings.binding_id",
            ],
            name="fk_line_link_intents_tenant_binding",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "target_membership_id", "target_user_id"],
            [
                "tenant_memberships.tenant_id",
                "tenant_memberships.membership_id",
                "tenant_memberships.user_id",
            ],
            name="fk_line_link_intents_target_membership_user",
        ),
        ForeignKeyConstraint(
            [
                "tenant_id",
                "binding_id",
                "target_user_id",
                "target_membership_id",
                "link_session_id",
            ],
            [
                "line_account_link_sessions.tenant_id",
                "line_account_link_sessions.binding_id",
                "line_account_link_sessions.user_id",
                "line_account_link_sessions.membership_id",
                "line_account_link_sessions.link_session_id",
            ],
            name="fk_line_link_intents_completion_session",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "audit_event_id"],
            ["events.tenant_id", "events.event_id"],
            name="fk_line_link_intents_audit_event",
        ),
        ForeignKeyConstraint(
            ["identity_link_id", "direct_identity_provider"],
            ["identity_links.identity_link_id", "identity_links.provider"],
            name="fk_line_link_intents_direct_identity_link_provider",
        ),
        CheckConstraint(
            "state IN ('PENDING_DELIVERY', 'PENDING_HUMAN', "
            "'ISSUANCE_RESERVED', 'SESSION_COMMITTED', 'CONSUMED', "
            "'PENDING_DIRECT', 'DIRECT_CONSUMED', "
            "'CANCELLED', 'EXPIRED', 'FAILED', 'UNKNOWN')",
            name="ck_line_link_intents_state",
        ),
        CheckConstraint(
            "length(btrim(protocol_version)) > 0 AND recovery_generation > 0",
            name="ck_line_link_intents_source_fields",
        ),
        CheckConstraint(
            "handoff_digest ~ '^[0-9a-f]{64}$' "
            "AND source_event_digest ~ '^[0-9a-f]{64}$' "
            "AND subject_commitment ~ '^[0-9a-f]{64}$' "
            "AND (reserved_flow_digest IS NULL "
            "OR reserved_flow_digest ~ '^[0-9a-f]{64}$')",
            name="ck_line_link_intents_digests",
        ),
        CheckConstraint(
            "(cta_dispatch_committed_at IS NULL "
            "AND activation_expires_at IS NULL) "
            "OR (cta_dispatch_committed_at IS NOT NULL "
            "AND activation_expires_at IS NOT NULL)",
            name="ck_line_link_intents_dispatch_tuple",
        ),
        CheckConstraint(
            "cta_dispatch_committed_at IS NULL OR "
            "(cta_dispatch_committed_at >= created_at "
            "AND cta_dispatch_committed_at <= created_at + interval '15 seconds' "
            "AND activation_expires_at = "
            "cta_dispatch_committed_at + interval '3600 seconds')",
            name="ck_line_link_intents_dispatch_window",
        ),
        CheckConstraint(
            "(ready_at IS NULL AND human_expires_at IS NULL) "
            "OR (ready_at IS NOT NULL AND human_expires_at IS NOT NULL)",
            name="ck_line_link_intents_ready_tuple",
        ),
        CheckConstraint(
            "ready_at IS NULL OR "
            "(cta_dispatch_committed_at IS NOT NULL "
            "AND ready_at >= cta_dispatch_committed_at "
            "AND ready_at < activation_expires_at "
            "AND human_expires_at = ready_at + interval '3600 seconds')",
            name="ck_line_link_intents_ready_window",
        ),
        CheckConstraint(
            "(target_user_id IS NULL AND target_membership_id IS NULL) "
            "OR (target_user_id IS NOT NULL AND target_membership_id IS NOT NULL)",
            name="ck_line_link_intents_target_tuple",
        ),
        CheckConstraint(
            "(reserved_flow_digest IS NULL AND attempt_id IS NULL "
            "AND reservation_at IS NULL) "
            "OR (reserved_flow_digest IS NOT NULL AND attempt_id IS NOT NULL "
            "AND reservation_at IS NOT NULL)",
            name="ck_line_link_intents_reservation_tuple",
        ),
        CheckConstraint(
            "reservation_at IS NULL OR "
            "(ready_at IS NOT NULL "
            "AND target_user_id IS NOT NULL "
            "AND reservation_at >= ready_at "
            "AND reservation_at <= human_expires_at)",
            name="ck_line_link_intents_reservation_window",
        ),
        CheckConstraint(
            "provider_call_started_at IS NULL OR "
            "(reservation_at IS NOT NULL "
            "AND provider_call_started_at >= reservation_at "
            "AND provider_call_started_at <= "
            "reservation_at + interval '5 seconds')",
            name="ck_line_link_intents_provider_start_window",
        ),
        CheckConstraint(
            "provider_result_accepted_at IS NULL OR "
            "(provider_call_started_at IS NOT NULL "
            "AND provider_result_accepted_at >= provider_call_started_at "
            "AND provider_result_accepted_at <= "
            "reservation_at + interval '8 seconds')",
            name="ck_line_link_intents_provider_result_window",
        ),
        CheckConstraint(
            "(provider_result_accepted_at IS NULL AND link_session_id IS NULL) "
            "OR (provider_result_accepted_at IS NOT NULL "
            "AND link_session_id IS NOT NULL)",
            name="ck_line_link_intents_session_tuple",
        ),
        CheckConstraint(
            "absolute_not_after > created_at "
            "AND absolute_not_after <= created_at + interval '7893 seconds'",
            name="ck_line_link_intents_absolute_window",
        ),
        CheckConstraint(
            "state_version > 0",
            name="ck_line_link_intents_state_version",
        ),
        CheckConstraint(
            "(reason_code IS NULL OR "
            "reason_code ~ '^[A-Z][A-Z0-9_]*(?::[A-Z][A-Z0-9_]*)*$') "
            "AND ((state IN ('CANCELLED', 'EXPIRED', 'FAILED', 'UNKNOWN') "
            "AND reason_code IS NOT NULL) "
            "OR (state NOT IN ('CANCELLED', 'EXPIRED', 'FAILED', 'UNKNOWN') "
            "AND reason_code IS NULL))",
            name="ck_line_link_intents_reason_code",
        ),
        CheckConstraint(
            "(state = 'PENDING_DELIVERY' "
            "AND ready_at IS NULL AND target_user_id IS NULL "
            "AND reservation_at IS NULL) "
            "OR (state = 'PENDING_HUMAN' "
            "AND ready_at IS NOT NULL AND target_user_id IS NULL "
            "AND reservation_at IS NULL) "
            "OR (state = 'ISSUANCE_RESERVED' "
            "AND reservation_at IS NOT NULL AND link_session_id IS NULL) "
            "OR (state IN ('SESSION_COMMITTED', 'CONSUMED') "
            "AND link_session_id IS NOT NULL) "
            "OR (state = 'PENDING_DIRECT' AND ready_at IS NOT NULL "
            "AND target_user_id IS NULL AND reservation_at IS NULL "
            "AND link_session_id IS NULL) "
            "OR (state = 'DIRECT_CONSUMED' AND ready_at IS NOT NULL "
            "AND link_session_id IS NULL) "
            "OR (state = 'UNKNOWN' AND ((target_user_id IS NULL "
            "AND target_membership_id IS NULL "
            "AND reserved_flow_digest IS NULL AND attempt_id IS NULL "
            "AND reservation_at IS NULL "
            "AND provider_call_started_at IS NULL "
            "AND provider_result_accepted_at IS NULL "
            "AND link_session_id IS NULL) "
            "OR (target_user_id IS NOT NULL "
            "AND target_membership_id IS NOT NULL "
            "AND reserved_flow_digest IS NOT NULL "
            "AND attempt_id IS NOT NULL AND reservation_at IS NOT NULL "
            "AND provider_result_accepted_at IS NULL "
            "AND link_session_id IS NULL))) "
            "OR state IN ('CANCELLED', 'EXPIRED', 'FAILED')",
            name="ck_line_link_intents_state_shape",
        ),
        CheckConstraint(
            "(state NOT IN ('PENDING_DIRECT', 'DIRECT_CONSUMED') "
            "AND identity_link_id IS NULL AND direct_consumed_at IS NULL "
            "AND notification_state IS NULL) "
            "OR (state = 'PENDING_DIRECT' AND protocol_version = 'LINE_DIRECT_LINK_V3' "
            "AND identity_link_id IS NULL AND direct_consumed_at IS NULL "
            "AND notification_state IS NULL AND audit_event_id IS NULL "
            "AND target_user_id IS NULL AND target_membership_id IS NULL "
            "AND provider_call_started_at IS NULL "
            "AND provider_result_accepted_at IS NULL AND link_session_id IS NULL) "
            "OR (state = 'DIRECT_CONSUMED' AND protocol_version = 'LINE_DIRECT_LINK_V3' "
            "AND identity_link_id IS NOT NULL AND direct_consumed_at IS NOT NULL "
            "AND audit_event_id IS NOT NULL AND target_user_id IS NOT NULL "
            "AND target_membership_id IS NOT NULL "
            "AND notification_state IS NOT NULL "
            "AND notification_state IN ('SENT', 'FAILED', 'UNKNOWN') "
            "AND direct_consumed_at >= ready_at "
            "AND direct_consumed_at <= human_expires_at "
            "AND direct_consumed_at <= absolute_not_after "
            "AND link_session_id IS NULL AND provider_call_started_at IS NULL "
            "AND provider_result_accepted_at IS NULL)",
            name="ck_line_link_intents_direct_completion",
        ),
        Index(
            "uq_line_link_intents_handoff_digest",
            "handoff_digest",
            unique=True,
        ),
        Index(
            "uq_line_link_intents_source_event_digest",
            "source_event_digest",
            unique=True,
        ),
        Index(
            "uq_line_link_intents_attempt_id",
            "attempt_id",
            unique=True,
            postgresql_where=text("attempt_id IS NOT NULL"),
        ),
        Index(
            "uq_line_link_intents_reserved_flow_digest",
            "reserved_flow_digest",
            unique=True,
            postgresql_where=text("reserved_flow_digest IS NOT NULL"),
        ),
        Index(
            "uq_line_link_intents_one_live_subject",
            "tenant_id",
            "binding_id",
            "subject_commitment",
            unique=True,
            postgresql_where=text(
                "state IN ('PENDING_DELIVERY', 'PENDING_HUMAN', "
                "'ISSUANCE_RESERVED', 'SESSION_COMMITTED', 'PENDING_DIRECT')"
            ),
        ),
        Index(
            "ix_line_link_intents_absolute_not_after",
            "absolute_not_after",
        ),
        Index(
            "ix_line_link_intents_tenant_binding",
            "tenant_id",
            "binding_id",
        ),
        Index(
            "ix_line_link_intents_target_membership_user",
            "tenant_id",
            "target_membership_id",
            "target_user_id",
            postgresql_where=text(
                "target_membership_id IS NOT NULL AND target_user_id IS NOT NULL"
            ),
        ),
        Index(
            "ix_line_link_intents_completion_session",
            "tenant_id",
            "binding_id",
            "target_user_id",
            "target_membership_id",
            "link_session_id",
            postgresql_where=text("link_session_id IS NOT NULL"),
        ),
        Index(
            "ix_line_link_intents_audit_event",
            "tenant_id",
            "audit_event_id",
            postgresql_where=text("audit_event_id IS NOT NULL"),
        ),
    )

    intent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    binding_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    protocol_version: Mapped[str] = mapped_column(
        String(64), nullable=False, default="LINE_ACCOUNT_LINK_V2"
    )
    recovery_generation: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=1
    )
    handoff_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    source_event_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    subject_commitment: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    cta_dispatch_committed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    activation_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    ready_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    human_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    absolute_not_after: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    target_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    target_membership_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    reserved_flow_digest: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )
    attempt_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    reservation_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    provider_call_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    provider_result_accepted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    state: Mapped[str] = mapped_column(
        String(32), nullable=False, default="PENDING_DELIVERY"
    )
    reason_code: Mapped[str | None] = mapped_column(String(160), nullable=True)
    link_session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    state_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    audit_event_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    identity_link_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    direct_identity_provider: Mapped[str | None] = mapped_column(
        String(64),
        Computed("CASE WHEN state = 'DIRECT_CONSUMED' THEN 'LINE' ELSE NULL END", persisted=True),
        nullable=True,
    )
    direct_consumed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    notification_state: Mapped[str | None] = mapped_column(String(16), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class KnowledgeBase(Base):
    __tablename__ = "knowledge_bases"
    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_knowledge_base_tenant_name"),
        UniqueConstraint("tenant_id", "knowledge_base_id", name="uq_knowledge_bases_tenant_base"),
    )

    knowledge_base_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.tenant_id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="ACTIVE")
    default_acl_scope: Mapped[str] = mapped_column(String(64), nullable=False, default="PRIVATE_TO_CREATOR")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)


class KnowledgeRuntimeBinding(Base):
    __tablename__ = "knowledge_runtime_bindings"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "knowledge_base_id"],
            ["knowledge_bases.tenant_id", "knowledge_bases.knowledge_base_id"],
            name="fk_runtime_bindings_tenant_base",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "credential_ref"],
            ["secret_records.tenant_id", "secret_records.secret_id"],
            name="fk_runtime_bindings_tenant_credential",
        ),
        CheckConstraint(
            "status IN ('PROVISIONING', 'ACTIVE', 'FAILED', 'RETIRED')",
            name="ck_runtime_bindings_status",
        ),
        CheckConstraint(
            "status <> 'ACTIVE' OR "
            "(runtime_generation_id IS NOT NULL AND runtime_dataset_id IS NOT NULL "
            "AND credential_ref IS NOT NULL AND last_validated_at IS NOT NULL)",
            name="ck_runtime_bindings_active_complete",
        ),
        CheckConstraint(
            "status <> 'FAILED' OR last_error IS NOT NULL",
            name="ck_runtime_bindings_failed_error",
        ),
        CheckConstraint(
            "last_error IS NULL OR "
            "last_error ~ '^[A-Z][A-Z0-9_]*(?::[A-Z][A-Z0-9_]*)*$'",
            name="ck_runtime_bindings_error_code",
        ),
        Index(
            "uq_runtime_bindings_one_active",
            "tenant_id",
            "knowledge_base_id",
            "runtime_type",
            unique=True,
            postgresql_where=text("status = 'ACTIVE'"),
        ),
        Index(
            "uq_runtime_bindings_remote_dataset",
            "tenant_id",
            "runtime_type",
            "runtime_dataset_id",
            unique=True,
            postgresql_where=text("runtime_dataset_id IS NOT NULL"),
        ),
    )

    binding_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    knowledge_base_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    runtime_type: Mapped[str] = mapped_column(String(64), nullable=False)
    runtime_generation_id: Mapped[str] = mapped_column(String(255), nullable=False)
    runtime_dataset_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    credential_ref: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="PROVISIONING")
    last_validated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error: Mapped[str | None] = mapped_column(String(160), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class AnswerRuntimeBinding(Base):
    __tablename__ = "answer_runtime_bindings"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "credential_ref"],
            ["secret_records.tenant_id", "secret_records.secret_id"],
            name="fk_answer_runtime_bindings_tenant_credential",
        ),
        CheckConstraint(
            "status IN ('PROVISIONING', 'ACTIVE', 'FAILED', 'RETIRED')",
            name="ck_answer_runtime_bindings_status",
        ),
        CheckConstraint(
            "length(btrim(runtime_generation_id)) > 0",
            name="ck_answer_runtime_bindings_generation_nonempty",
        ),
        CheckConstraint(
            "status <> 'ACTIVE' OR "
            "(runtime_app_id IS NOT NULL AND length(btrim(runtime_app_id)) > 0 "
            "AND runtime_workflow_id IS NOT NULL "
            "AND length(btrim(runtime_workflow_id)) > 0 "
            "AND credential_ref IS NOT NULL AND last_validated_at IS NOT NULL)",
            name="ck_answer_runtime_bindings_active_complete",
        ),
        CheckConstraint(
            "status <> 'FAILED' OR last_error IS NOT NULL",
            name="ck_answer_runtime_bindings_failed_error",
        ),
        CheckConstraint(
            "last_error IS NULL OR "
            "last_error ~ '^[A-Z][A-Z0-9_]*(?::[A-Z][A-Z0-9_]*)*$'",
            name="ck_answer_runtime_bindings_error_code",
        ),
        Index(
            "uq_answer_runtime_bindings_one_active",
            "tenant_id",
            "runtime_type",
            unique=True,
            postgresql_where=text("status = 'ACTIVE'"),
        ),
    )

    binding_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "tenants.tenant_id",
            name="fk_answer_runtime_bindings_tenant",
            ondelete="CASCADE",
        ),
        nullable=False,
    )
    runtime_type: Mapped[str] = mapped_column(String(64), nullable=False)
    runtime_generation_id: Mapped[str] = mapped_column(String(255), nullable=False)
    runtime_app_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    runtime_workflow_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    credential_ref: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="PROVISIONING")
    last_validated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error: Mapped[str | None] = mapped_column(String(160), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class KnowledgeSource(Base):
    __tablename__ = "knowledge_sources"
    __table_args__ = (
        UniqueConstraint("tenant_id", "source_id", name="uq_knowledge_sources_tenant_source"),
        ForeignKeyConstraint(
            ["tenant_id", "knowledge_base_id"],
            ["knowledge_bases.tenant_id", "knowledge_bases.knowledge_base_id"],
            name="fk_knowledge_sources_tenant_base",
            ondelete="CASCADE",
        ),
    )

    source_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.tenant_id", ondelete="CASCADE"), nullable=False
    )
    knowledge_base_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    source_type: Mapped[str] = mapped_column(String(64), nullable=False)
    source_name: Mapped[str] = mapped_column(String(200), nullable=False)
    credential_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    health_status: Mapped[str] = mapped_column(String(32), nullable=False, default="UNKNOWN")
    freshness_status: Mapped[str] = mapped_column(String(32), nullable=False, default="UNKNOWN")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)


class KnowledgeSourceItem(Base):
    __tablename__ = "knowledge_source_items"
    __table_args__ = (
        CheckConstraint(
            "status IN ('ACTIVE','RECONCILE_REQUIRED','DELETED')",
            name="ck_source_items_status",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "source_id"],
            ["knowledge_sources.tenant_id", "knowledge_sources.source_id"],
            name="fk_source_items_tenant_source",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "document_id", "source_id"],
            ["documents.tenant_id", "documents.document_id", "documents.source_id"],
            name="fk_source_items_tenant_document_source",
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "tenant_id",
            "source_id",
            "source_item_id",
            name="uq_source_items_tenant_source_item",
        ),
        UniqueConstraint(
            "tenant_id",
            "source_id",
            "document_id",
            name="uq_source_items_tenant_source_document",
        ),
        Index(
            "ix_source_items_tenant_source_status",
            "tenant_id",
            "source_id",
            "status",
        ),
    )

    source_item_mapping_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    source_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    source_item_id: Mapped[str] = mapped_column(String(255), nullable=False)
    document_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    source_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    source_version: Mapped[str] = mapped_column(String(255), nullable=False)
    source_modified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(255), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="ACTIVE")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)


class KnowledgeSourceSyncState(Base):
    __tablename__ = "knowledge_source_sync_states"
    __table_args__ = (
        CheckConstraint(
            "scope_kind IN ('GOOGLE_DRIVE_FOLDER','SMB_SHARE')",
            name="ck_source_sync_states_scope_kind",
        ),
        CheckConstraint(
            "sync_generation >= 0",
            name="ck_source_sync_states_generation",
        ),
        CheckConstraint(
            "status IN ('NEVER_SYNCED','HEALTHY','DEGRADED','AUTH_REQUIRED')",
            name="ck_source_sync_states_status",
        ),
        CheckConstraint(
            "(status = 'NEVER_SYNCED' AND change_cursor IS NULL "
            "AND sync_generation = 0 AND last_successful_sync_at IS NULL "
            "AND last_error_code IS NULL) OR "
            "(status = 'HEALTHY' AND change_cursor IS NOT NULL "
            "AND sync_generation > 0 AND last_successful_sync_at IS NOT NULL "
            "AND last_error_code IS NULL) OR "
            "(status IN ('DEGRADED','AUTH_REQUIRED') AND last_error_code IS NOT NULL)",
            name="ck_source_sync_states_state_shape",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "source_id"],
            ["knowledge_sources.tenant_id", "knowledge_sources.source_id"],
            name="fk_source_sync_states_tenant_source",
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "tenant_id",
            "source_id",
            name="uq_source_sync_states_tenant_source",
        ),
    )

    source_sync_state_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    source_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    scope_kind: Mapped[str] = mapped_column(String(64), nullable=False)
    scope_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    change_cursor: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    sync_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="NEVER_SYNCED")
    last_successful_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(String(96), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)


class Document(Base):
    __tablename__ = "documents"
    __table_args__ = (
        CheckConstraint(
            "lifecycle_status IN ('ACTIVE', 'DELETING', 'DELETED')",
            name="ck_documents_lifecycle_status",
        ),
        UniqueConstraint("tenant_id", "document_id", name="uq_documents_tenant_document"),
        UniqueConstraint("tenant_id", "source_id", "document_id", name="uq_documents_source_identity"),
        UniqueConstraint(
            "tenant_id",
            "knowledge_base_id",
            "document_id",
            name="uq_documents_tenant_base_document",
        ),
        UniqueConstraint(
            "tenant_id",
            "document_id",
            "source_id",
            name="uq_documents_tenant_document_source",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "knowledge_base_id"],
            ["knowledge_bases.tenant_id", "knowledge_bases.knowledge_base_id"],
            name="fk_documents_tenant_base",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "source_id"],
            ["knowledge_sources.tenant_id", "knowledge_sources.source_id"],
            name="fk_documents_tenant_source",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "created_by_membership_id"],
            ["tenant_memberships.tenant_id", "tenant_memberships.membership_id"],
            name="fk_documents_tenant_creator_membership",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["document_id", "active_document_version_id"],
            ["document_versions.document_id", "document_versions.document_version_id"],
            name="fk_documents_active_version",
        ),
    )

    document_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.tenant_id", ondelete="CASCADE"), nullable=False
    )
    knowledge_base_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    source_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    lifecycle_status: Mapped[str] = mapped_column(String(32), nullable=False, default="ACTIVE")
    active_document_version_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    created_by_membership_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)


class DocumentVersion(Base):
    __tablename__ = "document_versions"
    __table_args__ = (
        UniqueConstraint("document_id", "version_number", name="uq_document_version_number"),
        UniqueConstraint("document_id", "document_version_id", name="uq_document_versions_document_version"),
    )

    document_version_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("documents.document_id", ondelete="CASCADE"), nullable=False
    )
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    source_version: Mapped[str | None] = mapped_column(String(255), nullable=True)
    content_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    readiness_status: Mapped[str] = mapped_column(String(32), nullable=False, default="PROCESSING")
    active_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class UploadedFile(Base):
    __tablename__ = "uploaded_files"
    __table_args__ = (
        UniqueConstraint("document_version_id", name="uq_uploaded_files_document_version"),
        UniqueConstraint(
            "tenant_id", "storage_key", name="uq_uploaded_files_tenant_storage_key"
        ),
        ForeignKeyConstraint(
            ["tenant_id", "document_id"],
            ["documents.tenant_id", "documents.document_id"],
            name="fk_uploaded_files_tenant_document",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["document_id", "document_version_id"],
            ["document_versions.document_id", "document_versions.document_version_id"],
            name="fk_uploaded_files_document_version",
            ondelete="CASCADE",
        ),
        CheckConstraint("size_bytes >= 0", name="ck_uploaded_files_size_nonnegative"),
        CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="ck_uploaded_files_sha256"),
    )

    uploaded_file_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    document_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    document_version_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    original_filename: Mapped[str] = mapped_column(String(500), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(255), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    retention_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class KnowledgeAclEntry(Base):
    __tablename__ = "knowledge_acl_entries"
    __table_args__ = (
        UniqueConstraint("tenant_id", "acl_entry_id", "document_id", name="uq_acl_exact_document_identity"),
        ForeignKeyConstraint(
            ["tenant_id", "knowledge_base_id"],
            ["knowledge_bases.tenant_id", "knowledge_bases.knowledge_base_id"],
            name="fk_knowledge_acl_tenant_base",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "knowledge_base_id", "document_id"],
            ["documents.tenant_id", "documents.knowledge_base_id", "documents.document_id"],
            name="fk_knowledge_acl_tenant_document",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "membership_id"],
            ["tenant_memberships.tenant_id", "tenant_memberships.membership_id"],
            name="fk_knowledge_acl_tenant_membership",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "department_id"],
            ["departments.tenant_id", "departments.department_id"],
            name="fk_knowledge_acl_tenant_department",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "role_id"],
            ["roles.tenant_id", "roles.role_id"],
            name="fk_knowledge_acl_tenant_role",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "created_by_membership_id"],
            ["tenant_memberships.tenant_id", "tenant_memberships.membership_id"],
            name="fk_knowledge_acl_tenant_actor",
        ),
        CheckConstraint(
            "(subject_type = 'TENANT' AND membership_id IS NULL "
            "AND department_id IS NULL AND role_id IS NULL) OR "
            "(subject_type = 'MEMBERSHIP' AND membership_id IS NOT NULL "
            "AND department_id IS NULL AND role_id IS NULL) OR "
            "(subject_type = 'DEPARTMENT' AND membership_id IS NULL "
            "AND department_id IS NOT NULL AND role_id IS NULL) OR "
            "(subject_type = 'ROLE' AND membership_id IS NULL "
            "AND department_id IS NULL AND role_id IS NOT NULL)",
            name="ck_knowledge_acl_subject_shape",
        ),
        CheckConstraint(
            "status IN ('ACTIVE', 'REVOKED')",
            name="ck_knowledge_acl_status",
        ),
        CheckConstraint(
            "(status = 'ACTIVE' AND revoked_at IS NULL) OR "
            "(status = 'REVOKED' AND revoked_at IS NOT NULL)",
            name="ck_knowledge_acl_revocation_state",
        ),
        Index(
            "ix_knowledge_acl_resource",
            "tenant_id",
            "knowledge_base_id",
            "document_id",
            "status",
        ),
    )

    acl_entry_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    knowledge_base_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    document_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    subject_type: Mapped[str] = mapped_column(String(32), nullable=False)
    membership_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    department_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    role_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="ACTIVE")
    created_by_membership_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class KnowledgeSourceAclPolicy(Base):
    """Authoritative, versioned Dedicated NAS source policy (DEMO-NAS)."""
    __table__ = Table(
        "knowledge_source_acl_policies", Base.metadata,
        Column("policy_id", UUID(as_uuid=True), primary_key=True, default=uuid.uuid4),
        Column("tenant_id", UUID(as_uuid=True), nullable=False),
        Column("source_id", UUID(as_uuid=True), nullable=False),
        Column("policy_version", Integer, nullable=False),
        Column("status", String(32), nullable=False, default="DRAFT"),
        Column("legacy_resolution", String(64), nullable=False, default="NONE"),
        Column("created_by_membership_id", UUID(as_uuid=True), nullable=False),
        Column("created_at", DateTime(timezone=True), nullable=False, default=utcnow),
        Column("updated_at", DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow),
        Column("activated_at", DateTime(timezone=True)),
        Column("revoked_at", DateTime(timezone=True)),
        ForeignKeyConstraint(["tenant_id", "source_id"],
            ["knowledge_sources.tenant_id", "knowledge_sources.source_id"], ondelete="CASCADE"),
        ForeignKeyConstraint(["tenant_id", "created_by_membership_id"],
            ["tenant_memberships.tenant_id", "tenant_memberships.membership_id"]),
        UniqueConstraint("tenant_id", "source_id", "policy_id", name="uq_source_policy_identity"),
        UniqueConstraint("tenant_id", "source_id", "policy_version", name="uq_source_policy_version"),
        UniqueConstraint("tenant_id", "policy_id", name="uq_source_policy_tenant_identity"),
        CheckConstraint("policy_version > 0", name="ck_source_policy_positive_version"),
        CheckConstraint("status IN ('DRAFT','ACTIVE','SUPERSEDED','REVOKED')", name="ck_source_policy_status"),
        CheckConstraint("legacy_resolution IN ('NONE','SUPERSEDE_ALL_CURRENT_SOURCE_DOCUMENT_ACLS')",
                        name="ck_source_policy_legacy_resolution"),
        Index("uq_source_policy_one_draft", "tenant_id", "source_id", unique=True,
              postgresql_where=text("status = 'DRAFT'")),
        Index("uq_source_policy_one_effective", "tenant_id", "source_id", unique=True,
              postgresql_where=text("status IN ('ACTIVE','REVOKED')")),
    )


class KnowledgeSourceAclPolicySubject(Base):
    __table__ = Table(
        "knowledge_source_acl_policy_subjects", Base.metadata,
        Column("subject_id", UUID(as_uuid=True), primary_key=True, default=uuid.uuid4),
        Column("tenant_id", UUID(as_uuid=True), nullable=False),
        Column("policy_id", UUID(as_uuid=True), nullable=False),
        Column("subject_type", String(32), nullable=False),
        Column("membership_id", UUID(as_uuid=True)),
        Column("department_id", UUID(as_uuid=True)),
        Column("role_id", UUID(as_uuid=True)),
        ForeignKeyConstraint(["tenant_id", "policy_id"],
            ["knowledge_source_acl_policies.tenant_id", "knowledge_source_acl_policies.policy_id"], ondelete="CASCADE"),
        ForeignKeyConstraint(["tenant_id", "membership_id"],
            ["tenant_memberships.tenant_id", "tenant_memberships.membership_id"]),
        ForeignKeyConstraint(["tenant_id", "department_id"],
            ["departments.tenant_id", "departments.department_id"]),
        ForeignKeyConstraint(["tenant_id", "role_id"], ["roles.tenant_id", "roles.role_id"]),
        CheckConstraint(
            "(subject_type='MEMBERSHIP' AND membership_id IS NOT NULL AND department_id IS NULL AND role_id IS NULL) OR "
            "(subject_type='DEPARTMENT' AND membership_id IS NULL AND department_id IS NOT NULL AND role_id IS NULL) OR "
            "(subject_type='ROLE' AND membership_id IS NULL AND department_id IS NULL AND role_id IS NOT NULL)",
            name="ck_source_policy_subject_shape"),
        *(Index(f"uq_source_policy_subject_{column}", "tenant_id", "policy_id", column, unique=True,
                postgresql_where=text(f"{column} IS NOT NULL"))
          for column in ("membership_id", "department_id", "role_id")),
    )


class KnowledgeSourceAclGrantProvenance(Base):
    __table__ = Table(
        "knowledge_source_acl_grant_provenance", Base.metadata,
        Column("provenance_id", UUID(as_uuid=True), primary_key=True, default=uuid.uuid4),
        Column("tenant_id", UUID(as_uuid=True), nullable=False),
        Column("source_id", UUID(as_uuid=True), nullable=False),
        Column("policy_id", UUID(as_uuid=True), nullable=False),
        Column("document_id", UUID(as_uuid=True), nullable=False),
        Column("acl_entry_id", UUID(as_uuid=True), nullable=False),
        Column("kind", String(32), nullable=False),
        Column("created_at", DateTime(timezone=True), nullable=False, default=utcnow),
        ForeignKeyConstraint(["tenant_id", "source_id", "policy_id"],
            ["knowledge_source_acl_policies.tenant_id", "knowledge_source_acl_policies.source_id",
             "knowledge_source_acl_policies.policy_id"], ondelete="CASCADE"),
        ForeignKeyConstraint(["tenant_id", "source_id", "document_id"],
            ["documents.tenant_id", "documents.source_id", "documents.document_id"], ondelete="CASCADE"),
        ForeignKeyConstraint(["tenant_id", "acl_entry_id", "document_id"],
            ["knowledge_acl_entries.tenant_id", "knowledge_acl_entries.acl_entry_id",
             "knowledge_acl_entries.document_id"], ondelete="CASCADE"),
        UniqueConstraint("tenant_id", "acl_entry_id", name="uq_source_policy_acl_provenance"),
        CheckConstraint("kind IN ('SOURCE_POLICY_MANAGED','LEGACY_SUPERSEDED')", name="ck_source_policy_provenance_kind"),
    )


class KnowledgeRuntimeMapping(Base):
    __tablename__ = "knowledge_runtime_mappings"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "knowledge_base_id", "document_id"],
            [
                "documents.tenant_id",
                "documents.knowledge_base_id",
                "documents.document_id",
            ],
            name="fk_runtime_mappings_tenant_document",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["document_id", "document_version_id"],
            ["document_versions.document_id", "document_versions.document_version_id"],
            name="fk_runtime_mappings_document_version",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "status IN ('BUILDING', 'READY', 'FAILED', 'RETIRED')",
            name="ck_runtime_mappings_status",
        ),
        CheckConstraint(
            "status <> 'READY' OR "
            "(runtime_generation_id IS NOT NULL AND runtime_dataset_id IS NOT NULL "
            "AND runtime_document_id IS NOT NULL AND last_validated_at IS NOT NULL)",
            name="ck_runtime_mappings_ready_complete",
        ),
        Index(
            "uq_runtime_mappings_one_ready",
            "tenant_id",
            "document_version_id",
            "runtime_type",
            unique=True,
            postgresql_where=text("status = 'READY'"),
        ),
        Index(
            "uq_runtime_mappings_remote_object",
            "tenant_id",
            "runtime_type",
            "runtime_dataset_id",
            "runtime_document_id",
            unique=True,
            postgresql_where=text(
                "runtime_dataset_id IS NOT NULL AND runtime_document_id IS NOT NULL"
            ),
        ),
    )

    mapping_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    knowledge_base_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    document_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    document_version_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    runtime_type: Mapped[str] = mapped_column(String(64), nullable=False)
    runtime_generation_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    runtime_dataset_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    runtime_document_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(64), nullable=False, default="BUILDING")
    last_validated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class CitationEvidenceMapping(Base):
    __tablename__ = "citation_evidence_mappings"
    __table_args__ = (
        ForeignKeyConstraint(
            ["runtime_mapping_id"],
            ["knowledge_runtime_mappings.mapping_id"],
            name="fk_citation_evidence_runtime_mapping",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "jsonb_typeof(locator_json) = 'object'",
            name="ck_citation_evidence_locator_object",
        ),
        CheckConstraint(
            "content_hash ~ '^[0-9a-f]{64}$'",
            name="ck_citation_evidence_content_hash",
        ),
    )

    runtime_mapping_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    runtime_segment_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    locator_json: Mapped[dict] = mapped_column(JSONB, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class Conversation(Base):
    __tablename__ = "conversations"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "conversation_id",
            name="uq_conversations_tenant_conversation",
        ),
        UniqueConstraint(
            "tenant_id",
            "conversation_id",
            "owner_membership_id",
            name="uq_conversations_tenant_conversation_owner",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "owner_membership_id"],
            ["tenant_memberships.tenant_id", "tenant_memberships.membership_id"],
            name="fk_conversations_tenant_owner",
        ),
        CheckConstraint(
            "origin_channel IN ('WEB', 'LINE')",
            name="ck_conversations_origin_channel",
        ),
        CheckConstraint(
            "visibility = 'OWNER_ONLY'",
            name="ck_conversations_visibility",
        ),
        CheckConstraint(
            "status IN ('ACTIVE', 'ARCHIVED')",
            name="ck_conversations_status",
        ),
        Index(
            "ix_conversations_owner_status",
            "tenant_id",
            "owner_membership_id",
            "status",
            "updated_at",
        ),
    )

    conversation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "tenants.tenant_id",
            name="fk_conversations_tenant",
            ondelete="CASCADE",
        ),
        nullable=False,
    )
    owner_membership_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    origin_channel: Mapped[str] = mapped_column(String(32), nullable=False)
    visibility: Mapped[str] = mapped_column(
        String(32), nullable=False, default="OWNER_ONLY"
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="ACTIVE")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "message_id", name="uq_messages_tenant_message"
        ),
        UniqueConstraint(
            "tenant_id",
            "message_id",
            "role",
            name="uq_messages_tenant_message_role",
        ),
        UniqueConstraint(
            "tenant_id",
            "conversation_id",
            "ordinal",
            name="uq_messages_conversation_ordinal",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "conversation_id"],
            ["conversations.tenant_id", "conversations.conversation_id"],
            name="fk_messages_tenant_conversation",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "membership_id"],
            ["tenant_memberships.tenant_id", "tenant_memberships.membership_id"],
            name="fk_messages_tenant_membership",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "conversation_id", "membership_id"],
            [
                "conversations.tenant_id",
                "conversations.conversation_id",
                "conversations.owner_membership_id",
            ],
            name="fk_messages_conversation_owner",
        ),
        CheckConstraint("ordinal > 0", name="ck_messages_ordinal_positive"),
        CheckConstraint("role IN ('USER', 'ASSISTANT')", name="ck_messages_role"),
        CheckConstraint("channel IN ('WEB', 'LINE')", name="ck_messages_channel"),
        CheckConstraint(
            "(role = 'USER' AND membership_id IS NOT NULL "
            "AND answer_status IS NULL) OR "
            "(role = 'ASSISTANT' AND membership_id IS NULL "
            "AND answer_status IS NOT NULL)",
            name="ck_messages_role_shape",
        ),
        CheckConstraint(
            "answer_status IS NULL OR answer_status IN "
            "('ANSWERED', 'PARTIAL', 'UNVERIFIED', 'NO_SOURCE', "
            "'TOOL_FAILED', 'DENIED', 'UNANSWERED')",
            name="ck_messages_answer_status",
        ),
        CheckConstraint(
            "length(btrim(content)) > 0", name="ck_messages_content_nonempty"
        ),
        CheckConstraint(
            "length(btrim(trace_id)) > 0", name="ck_messages_trace_nonempty"
        ),
        CheckConstraint(
            "jsonb_typeof(runtime_metadata_json) = 'object'",
            name="ck_messages_runtime_metadata_object",
        ),
        Index("ix_messages_tenant_trace", "tenant_id", "trace_id"),
    )

    message_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    membership_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    channel: Mapped[str] = mapped_column(String(32), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    answer_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    trace_id: Mapped[str] = mapped_column(String(128), nullable=False)
    runtime_metadata_json: Mapped[dict] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )


class MessageCitation(Base):
    __tablename__ = "message_citations"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "message_id",
            "ordinal",
            name="uq_message_citations_message_ordinal",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "message_id", "message_role"],
            ["messages.tenant_id", "messages.message_id", "messages.role"],
            name="fk_message_citations_tenant_message_role",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "document_id"],
            ["documents.tenant_id", "documents.document_id"],
            name="fk_message_citations_tenant_document",
        ),
        ForeignKeyConstraint(
            ["document_id", "document_version_id"],
            ["document_versions.document_id", "document_versions.document_version_id"],
            name="fk_message_citations_document_version",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "source_id"],
            ["knowledge_sources.tenant_id", "knowledge_sources.source_id"],
            name="fk_message_citations_tenant_source",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "document_id", "source_id"],
            ["documents.tenant_id", "documents.document_id", "documents.source_id"],
            name="fk_message_citations_tenant_document_source",
        ),
        CheckConstraint(
            "message_role = 'ASSISTANT'",
            name="ck_message_citations_assistant",
        ),
        CheckConstraint(
            "ordinal > 0", name="ck_message_citations_ordinal_positive"
        ),
        CheckConstraint(
            "jsonb_typeof(locator_json) = 'object'",
            name="ck_message_citations_locator_object",
        ),
        CheckConstraint(
            "jsonb_typeof(display_snapshot_json) = 'object'",
            name="ck_message_citations_display_object",
        ),
        CheckConstraint(
            "jsonb_typeof(source_snapshot_json) = 'object'",
            name="ck_message_citations_source_object",
        ),
        Index(
            "ix_message_citations_document_history",
            "tenant_id",
            "document_id",
            "document_version_id",
        ),
    )

    citation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    message_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    message_role: Mapped[str] = mapped_column(
        String(32), nullable=False, default="ASSISTANT"
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    document_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    document_version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    source_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    locator_json: Mapped[dict] = mapped_column(JSONB, nullable=False)
    display_snapshot_json: Mapped[dict] = mapped_column(JSONB, nullable=False)
    source_snapshot_json: Mapped[dict] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )


class Event(Base):
    __tablename__ = "events"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "event_id",
            name="uq_events_tenant_event",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "deployment_id"],
            ["deployments.tenant_id", "deployments.deployment_id"],
            name="fk_events_tenant_deployment",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "instance_id"],
            ["instances.tenant_id", "instances.instance_id"],
            name="fk_events_tenant_instance",
        ),
        CheckConstraint(
            "deployment_id IS NULL OR tenant_id IS NOT NULL",
            name="ck_events_deployment_requires_tenant",
        ),
        CheckConstraint(
            "instance_id IS NULL OR tenant_id IS NOT NULL",
            name="ck_events_instance_requires_tenant",
        ),
    )

    event_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    event_type: Mapped[str] = mapped_column(String(160), nullable=False, index=True)
    schema_version: Mapped[str] = mapped_column(String(32), nullable=False, default="1")
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, index=True)
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.tenant_id", ondelete="CASCADE"), nullable=True, index=True
    )
    deployment_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, index=True)
    instance_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, index=True)
    actor_type: Mapped[str] = mapped_column(String(32), nullable=False, default="SYSTEM")
    actor_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    source: Mapped[str] = mapped_column(String(128), nullable=False, default="gateway")
    severity: Mapped[str] = mapped_column(String(32), nullable=False, default="INFO")
    sensitivity: Mapped[str] = mapped_column(String(32), nullable=False, default="STANDARD")
    trace_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    correlation_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    resource_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    resource_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
