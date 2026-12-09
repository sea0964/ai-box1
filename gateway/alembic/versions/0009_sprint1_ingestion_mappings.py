"""Add Sprint 1 uploaded-file and runtime evidence mappings.

Revision ID: 0009_sprint1_ingestion
Revises: 0008_deploy_instance_states
Create Date: 2026-08-30
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0009_sprint1_ingestion"
down_revision: str | None = "0008_deploy_instance_states"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UUID = postgresql.UUID(as_uuid=True)


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_documents_tenant_base_document",
        "documents",
        ["tenant_id", "knowledge_base_id", "document_id"],
    )

    op.create_table(
        "uploaded_files",
        sa.Column("uploaded_file_id", UUID, nullable=False),
        sa.Column("tenant_id", UUID, nullable=False),
        sa.Column("document_id", UUID, nullable=False),
        sa.Column("document_version_id", UUID, nullable=False),
        sa.Column("storage_key", sa.String(length=1024), nullable=False),
        sa.Column("original_filename", sa.String(length=500), nullable=False),
        sa.Column("mime_type", sa.String(length=255), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("retention_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("size_bytes >= 0", name="ck_uploaded_files_size_nonnegative"),
        sa.CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="ck_uploaded_files_sha256"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "document_id"],
            ["documents.tenant_id", "documents.document_id"],
            name="fk_uploaded_files_tenant_document",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["document_id", "document_version_id"],
            ["document_versions.document_id", "document_versions.document_version_id"],
            name="fk_uploaded_files_document_version",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("uploaded_file_id"),
        sa.UniqueConstraint(
            "document_version_id", name="uq_uploaded_files_document_version"
        ),
        sa.UniqueConstraint(
            "tenant_id", "storage_key", name="uq_uploaded_files_tenant_storage_key"
        ),
    )

    op.create_table(
        "knowledge_runtime_mappings",
        sa.Column("mapping_id", UUID, nullable=False),
        sa.Column("tenant_id", UUID, nullable=False),
        sa.Column("knowledge_base_id", UUID, nullable=False),
        sa.Column("document_id", UUID, nullable=False),
        sa.Column("document_version_id", UUID, nullable=False),
        sa.Column("runtime_type", sa.String(length=64), nullable=False),
        sa.Column("runtime_generation_id", sa.String(length=255), nullable=True),
        sa.Column("runtime_dataset_id", sa.String(length=255), nullable=True),
        sa.Column("runtime_document_id", sa.String(length=255), nullable=True),
        sa.Column("status", sa.String(length=64), nullable=False),
        sa.Column("last_validated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(length=2000), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('BUILDING', 'READY', 'FAILED', 'RETIRED')",
            name="ck_runtime_mappings_status",
        ),
        sa.CheckConstraint(
            "status <> 'READY' OR "
            "(runtime_generation_id IS NOT NULL AND runtime_dataset_id IS NOT NULL "
            "AND runtime_document_id IS NOT NULL AND last_validated_at IS NOT NULL)",
            name="ck_runtime_mappings_ready_complete",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "knowledge_base_id", "document_id"],
            [
                "documents.tenant_id",
                "documents.knowledge_base_id",
                "documents.document_id",
            ],
            name="fk_runtime_mappings_tenant_document",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["document_id", "document_version_id"],
            ["document_versions.document_id", "document_versions.document_version_id"],
            name="fk_runtime_mappings_document_version",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("mapping_id"),
        sa.UniqueConstraint(
            "tenant_id",
            "runtime_type",
            "runtime_generation_id",
            name="uq_runtime_mappings_runtime_object",
        ),
    )
    op.create_index(
        "uq_runtime_mappings_one_ready",
        "knowledge_runtime_mappings",
        ["tenant_id", "document_version_id", "runtime_type"],
        unique=True,
        postgresql_where=sa.text("status = 'READY'"),
    )

    op.create_table(
        "citation_evidence_mappings",
        sa.Column("runtime_mapping_id", UUID, nullable=False),
        sa.Column("runtime_segment_id", sa.String(length=255), nullable=False),
        sa.Column(
            "locator_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "jsonb_typeof(locator_json) = 'object'",
            name="ck_citation_evidence_locator_object",
        ),
        sa.CheckConstraint(
            "content_hash ~ '^[0-9a-f]{64}$'",
            name="ck_citation_evidence_content_hash",
        ),
        sa.ForeignKeyConstraint(
            ["runtime_mapping_id"],
            ["knowledge_runtime_mappings.mapping_id"],
            name="fk_citation_evidence_runtime_mapping",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("runtime_mapping_id", "runtime_segment_id"),
    )


def downgrade() -> None:
    op.drop_table("citation_evidence_mappings")
    op.drop_index("uq_runtime_mappings_one_ready", table_name="knowledge_runtime_mappings")
    op.drop_table("knowledge_runtime_mappings")
    op.drop_table("uploaded_files")
    op.drop_constraint(
        "uq_documents_tenant_base_document", "documents", type_="unique"
    )
