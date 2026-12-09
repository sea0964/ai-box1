"""Add compliance profile and bounded compliance evidence metadata.

Revision ID: 0019_compliance_profile
Revises: 0018_narrow_deployment_modes
Create Date: 2026-09-03
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0019_compliance_profile"
down_revision: str | None = "0018_narrow_deployment_modes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "deployments",
        sa.Column(
            "compliance_profile",
            sa.String(length=32),
            nullable=False,
            server_default="STANDARD",
        ),
    )
    op.add_column(
        "deployments",
        sa.Column("compliance_policy_version", sa.String(length=96), nullable=True),
    )
    op.create_check_constraint(
        "ck_deployments_compliance_profile",
        "deployments",
        "compliance_profile IN ('STANDARD','TW_GOV_ELIGIBLE')",
    )
    op.create_check_constraint(
        "ck_deployments_compliance_policy_version",
        "deployments",
        "(compliance_profile = 'STANDARD' AND compliance_policy_version IS NULL) OR "
        "(compliance_profile = 'TW_GOV_ELIGIBLE' AND compliance_policy_version IS NOT NULL "
        "AND length(compliance_policy_version) BETWEEN 1 AND 96)",
    )

    op.create_table(
        "model_provider_compliance_metadata",
        sa.Column("provider_metadata_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("deployment_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("provider_type", sa.String(length=96), nullable=False),
        sa.Column("model_ref", sa.String(length=255), nullable=False),
        sa.Column("origin", sa.String(length=32), nullable=False),
        sa.Column("model_origin", sa.String(length=32), nullable=False),
        sa.Column("processing_region", sa.String(length=96), nullable=False),
        sa.Column("processing_jurisdiction", sa.String(length=32), nullable=False),
        sa.Column("storage_region", sa.String(length=96), nullable=False),
        sa.Column("storage_jurisdiction", sa.String(length=32), nullable=False),
        sa.Column("dr_region", sa.String(length=96), nullable=True),
        sa.Column("dr_jurisdiction", sa.String(length=32), nullable=True),
        sa.Column("eligible_tw_gov", sa.Boolean(), nullable=True),
        sa.Column("evidence_version", sa.String(length=96), nullable=False),
        sa.Column("evidence_ref", sa.String(length=512), nullable=False),
        sa.Column("evidence_verified_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("provider_ownership_evidence_ref", sa.String(length=512), nullable=True),
        sa.Column("provider_ownership_assessment", sa.String(length=32), nullable=False),
        sa.Column(
            "collaborator_ownership_evidence_refs",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("collaborator_ownership_assessment", sa.String(length=32), nullable=False),
        sa.Column("system_log_audit_evidence_ref", sa.String(length=512), nullable=True),
        sa.Column("cloud_sla_evidence_ref", sa.String(length=512), nullable=True),
        sa.Column("rpo_evidence_ref", sa.String(length=512), nullable=True),
        sa.Column("data_use_terms_evidence_ref", sa.String(length=512), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "provider_ownership_assessment IN ('ELIGIBLE','INELIGIBLE','UNKNOWN')",
            name="ck_model_provider_compliance_provider_ownership",
        ),
        sa.CheckConstraint(
            "collaborator_ownership_assessment IN ('ELIGIBLE','INELIGIBLE','UNKNOWN')",
            name="ck_model_provider_compliance_collaborator_ownership",
        ),
        sa.CheckConstraint(
            "(dr_region IS NULL AND dr_jurisdiction IS NULL) OR "
            "(dr_region IS NOT NULL AND dr_jurisdiction IS NOT NULL)",
            name="ck_model_provider_compliance_dr_pair",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "deployment_id"],
            ["deployments.tenant_id", "deployments.deployment_id"],
            name="fk_model_provider_compliance_tenant_deployment",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("provider_metadata_id"),
        sa.UniqueConstraint(
            "tenant_id", "deployment_id", "provider_type", "model_ref",
            name="uq_model_provider_compliance_identity",
        ),
    )
    op.create_index(
        "ix_model_provider_compliance_metadata_tenant_id",
        "model_provider_compliance_metadata",
        ["tenant_id"],
    )
    op.create_index(
        "ix_model_provider_compliance_metadata_deployment_id",
        "model_provider_compliance_metadata",
        ["deployment_id"],
    )

    op.create_table(
        "compliance_evidence_records",
        sa.Column("evidence_record_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("deployment_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("evidence_type", sa.String(length=64), nullable=False),
        sa.Column("policy_version", sa.String(length=96), nullable=False),
        sa.Column("source_commit_sha", sa.String(length=64), nullable=False),
        sa.Column("release_version", sa.String(length=64), nullable=False),
        sa.Column("artifact_sha256", sa.String(length=64), nullable=False),
        sa.Column("evidence_ref", sa.String(length=512), nullable=False),
        sa.Column("evidence_date", sa.Date(), nullable=False),
        sa.Column("valid_until", sa.Date(), nullable=True),
        sa.Column("assessment_assessor", sa.String(length=255), nullable=True),
        sa.Column("assessment_scope", sa.String(length=512), nullable=True),
        sa.Column("assessment_status", sa.String(length=32), nullable=True),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "evidence_type IN ('THIRD_PARTY_SECURITY_ASSESSMENT',"
            "'CUSTOMER_DATA_EXPORT','USAGE_EVIDENCE','RESTORE_TEST')",
            name="ck_compliance_evidence_type",
        ),
        sa.CheckConstraint(
            "source_commit_sha ~ '^[0-9a-f]{40}([0-9a-f]{24})?$'",
            name="ck_compliance_evidence_source_commit_sha",
        ),
        sa.CheckConstraint(
            "artifact_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_compliance_evidence_artifact_sha256",
        ),
        sa.CheckConstraint(
            "(evidence_type = 'THIRD_PARTY_SECURITY_ASSESSMENT' AND "
            "assessment_assessor IS NOT NULL AND length(trim(assessment_assessor)) BETWEEN 1 AND 255 AND "
            "assessment_scope IS NOT NULL AND length(trim(assessment_scope)) BETWEEN 1 AND 512 AND "
            "assessment_status IN ('PASSED','FAILED','UNKNOWN')) OR "
            "(evidence_type <> 'THIRD_PARTY_SECURITY_ASSESSMENT' AND "
            "assessment_assessor IS NULL AND assessment_scope IS NULL AND assessment_status IS NULL)",
            name="ck_compliance_evidence_assessment_shape",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "deployment_id"],
            ["deployments.tenant_id", "deployments.deployment_id"],
            name="fk_compliance_evidence_tenant_deployment",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("evidence_record_id"),
    )
    op.create_index(
        "ix_compliance_evidence_records_tenant_id",
        "compliance_evidence_records",
        ["tenant_id"],
    )
    op.create_index(
        "ix_compliance_evidence_records_deployment_id",
        "compliance_evidence_records",
        ["deployment_id"],
    )
    op.create_index(
        "ix_compliance_evidence_records_evidence_type",
        "compliance_evidence_records",
        ["evidence_type"],
    )


def downgrade() -> None:
    op.drop_index("ix_compliance_evidence_records_evidence_type", table_name="compliance_evidence_records")
    op.drop_index("ix_compliance_evidence_records_deployment_id", table_name="compliance_evidence_records")
    op.drop_index("ix_compliance_evidence_records_tenant_id", table_name="compliance_evidence_records")
    op.drop_table("compliance_evidence_records")
    op.drop_index(
        "ix_model_provider_compliance_metadata_deployment_id",
        table_name="model_provider_compliance_metadata",
    )
    op.drop_index(
        "ix_model_provider_compliance_metadata_tenant_id",
        table_name="model_provider_compliance_metadata",
    )
    op.drop_table("model_provider_compliance_metadata")
    op.drop_constraint(
        "ck_deployments_compliance_policy_version", "deployments", type_="check"
    )
    op.drop_constraint(
        "ck_deployments_compliance_profile", "deployments", type_="check"
    )
    op.drop_column("deployments", "compliance_policy_version")
    op.drop_column("deployments", "compliance_profile")
