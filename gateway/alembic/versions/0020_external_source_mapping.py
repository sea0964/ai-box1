"""Add bounded external source mapping and sync state.

Revision ID: 0020_external_source_mapping
Revises: 0019_compliance_profile
Create Date: 2026-09-04
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0020_external_source_mapping"
down_revision: str | None = "0019_compliance_profile"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "knowledge_source_items",
        sa.Column("source_item_mapping_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("source_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("source_item_id", sa.String(length=255), nullable=False),
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("source_path", sa.String(length=1024), nullable=False),
        sa.Column("source_version", sa.String(length=255), nullable=False),
        sa.Column("source_modified_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("mime_type", sa.String(length=255), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('ACTIVE','RECONCILE_REQUIRED')",
            name="ck_source_items_status",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "source_id"],
            ["knowledge_sources.tenant_id", "knowledge_sources.source_id"],
            name="fk_source_items_tenant_source",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "document_id", "source_id"],
            ["documents.tenant_id", "documents.document_id", "documents.source_id"],
            name="fk_source_items_tenant_document_source",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("source_item_mapping_id"),
        sa.UniqueConstraint(
            "tenant_id",
            "source_id",
            "source_item_id",
            name="uq_source_items_tenant_source_item",
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "source_id",
            "document_id",
            name="uq_source_items_tenant_source_document",
        ),
    )
    op.create_index(
        "ix_source_items_tenant_source_status",
        "knowledge_source_items",
        ["tenant_id", "source_id", "status"],
    )

    op.create_table(
        "knowledge_source_sync_states",
        sa.Column("source_sync_state_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("source_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("scope_kind", sa.String(length=64), nullable=False),
        sa.Column("scope_ref", sa.String(length=255), nullable=False),
        sa.Column("change_cursor", sa.String(length=2048), nullable=True),
        sa.Column("sync_generation", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("last_successful_sync_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_code", sa.String(length=96), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "scope_kind = 'GOOGLE_DRIVE_FOLDER'",
            name="ck_source_sync_states_scope_kind",
        ),
        sa.CheckConstraint(
            "sync_generation >= 0",
            name="ck_source_sync_states_generation",
        ),
        sa.CheckConstraint(
            "status IN ('NEVER_SYNCED','HEALTHY','DEGRADED','AUTH_REQUIRED')",
            name="ck_source_sync_states_status",
        ),
        sa.CheckConstraint(
            "(status = 'NEVER_SYNCED' AND change_cursor IS NULL "
            "AND sync_generation = 0 AND last_successful_sync_at IS NULL "
            "AND last_error_code IS NULL) OR "
            "(status = 'HEALTHY' AND change_cursor IS NOT NULL "
            "AND sync_generation > 0 AND last_successful_sync_at IS NOT NULL "
            "AND last_error_code IS NULL) OR "
            "(status IN ('DEGRADED','AUTH_REQUIRED') AND last_error_code IS NOT NULL)",
            name="ck_source_sync_states_state_shape",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "source_id"],
            ["knowledge_sources.tenant_id", "knowledge_sources.source_id"],
            name="fk_source_sync_states_tenant_source",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("source_sync_state_id"),
        sa.UniqueConstraint(
            "tenant_id",
            "source_id",
            name="uq_source_sync_states_tenant_source",
        ),
    )


def downgrade() -> None:
    op.drop_table("knowledge_source_sync_states")
    op.drop_index(
        "ix_source_items_tenant_source_status",
        table_name="knowledge_source_items",
    )
    op.drop_table("knowledge_source_items")
