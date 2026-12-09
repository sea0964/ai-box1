"""Add tenant-safe Knowledge Runtime bindings.

Revision ID: 0011_runtime_binding
Revises: 0010_runtime_generation_identity
Create Date: 2026-08-30
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0011_runtime_binding"
down_revision: str | None = "0010_runtime_generation_identity"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UUID = postgresql.UUID(as_uuid=True)


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_secret_records_tenant_secret",
        "secret_records",
        ["tenant_id", "secret_id"],
    )
    op.create_table(
        "knowledge_runtime_bindings",
        sa.Column("binding_id", UUID, nullable=False),
        sa.Column("tenant_id", UUID, nullable=False),
        sa.Column("knowledge_base_id", UUID, nullable=False),
        sa.Column("runtime_type", sa.String(length=64), nullable=False),
        sa.Column("runtime_generation_id", sa.String(length=255), nullable=False),
        sa.Column("runtime_dataset_id", sa.String(length=255), nullable=True),
        sa.Column("credential_ref", UUID, nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("last_validated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(length=160), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('PROVISIONING', 'ACTIVE', 'FAILED', 'RETIRED')",
            name="ck_runtime_bindings_status",
        ),
        sa.CheckConstraint(
            "status <> 'ACTIVE' OR "
            "(runtime_generation_id IS NOT NULL AND runtime_dataset_id IS NOT NULL "
            "AND credential_ref IS NOT NULL AND last_validated_at IS NOT NULL)",
            name="ck_runtime_bindings_active_complete",
        ),
        sa.CheckConstraint(
            "status <> 'FAILED' OR last_error IS NOT NULL",
            name="ck_runtime_bindings_failed_error",
        ),
        sa.CheckConstraint(
            "last_error IS NULL OR "
            "last_error ~ '^[A-Z][A-Z0-9_]*(?::[A-Z][A-Z0-9_]*)*$'",
            name="ck_runtime_bindings_error_code",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "knowledge_base_id"],
            ["knowledge_bases.tenant_id", "knowledge_bases.knowledge_base_id"],
            name="fk_runtime_bindings_tenant_base",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "credential_ref"],
            ["secret_records.tenant_id", "secret_records.secret_id"],
            name="fk_runtime_bindings_tenant_credential",
        ),
        sa.PrimaryKeyConstraint("binding_id"),
    )
    op.create_index(
        "uq_runtime_bindings_one_active",
        "knowledge_runtime_bindings",
        ["tenant_id", "knowledge_base_id", "runtime_type"],
        unique=True,
        postgresql_where=sa.text("status = 'ACTIVE'"),
    )
    op.create_index(
        "uq_runtime_bindings_remote_dataset",
        "knowledge_runtime_bindings",
        ["tenant_id", "runtime_type", "runtime_dataset_id"],
        unique=True,
        postgresql_where=sa.text("runtime_dataset_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_runtime_bindings_remote_dataset",
        table_name="knowledge_runtime_bindings",
    )
    op.drop_index(
        "uq_runtime_bindings_one_active",
        table_name="knowledge_runtime_bindings",
    )
    op.drop_table("knowledge_runtime_bindings")
    op.drop_constraint(
        "uq_secret_records_tenant_secret",
        "secret_records",
        type_="unique",
    )
