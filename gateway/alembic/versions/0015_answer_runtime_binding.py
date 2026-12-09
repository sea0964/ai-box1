"""Add tenant-safe Answer Runtime bindings.

Revision ID: 0015_answer_runtime_binding
Revises: 0014_conversation_message_cite
Create Date: 2026-08-31
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0015_answer_runtime_binding"
down_revision: str | None = "0014_conversation_message_cite"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UUID = postgresql.UUID(as_uuid=True)


def upgrade() -> None:
    op.create_table(
        "answer_runtime_bindings",
        sa.Column("binding_id", UUID, nullable=False),
        sa.Column("tenant_id", UUID, nullable=False),
        sa.Column("runtime_type", sa.String(length=64), nullable=False),
        sa.Column("runtime_generation_id", sa.String(length=255), nullable=False),
        sa.Column("runtime_app_id", sa.String(length=255), nullable=True),
        sa.Column("runtime_workflow_id", sa.String(length=255), nullable=True),
        sa.Column("credential_ref", UUID, nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("last_validated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(length=160), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('PROVISIONING', 'ACTIVE', 'FAILED', 'RETIRED')",
            name="ck_answer_runtime_bindings_status",
        ),
        sa.CheckConstraint(
            "length(btrim(runtime_generation_id)) > 0",
            name="ck_answer_runtime_bindings_generation_nonempty",
        ),
        sa.CheckConstraint(
            "status <> 'ACTIVE' OR "
            "(runtime_app_id IS NOT NULL AND length(btrim(runtime_app_id)) > 0 "
            "AND runtime_workflow_id IS NOT NULL "
            "AND length(btrim(runtime_workflow_id)) > 0 "
            "AND credential_ref IS NOT NULL AND last_validated_at IS NOT NULL)",
            name="ck_answer_runtime_bindings_active_complete",
        ),
        sa.CheckConstraint(
            "status <> 'FAILED' OR last_error IS NOT NULL",
            name="ck_answer_runtime_bindings_failed_error",
        ),
        sa.CheckConstraint(
            "last_error IS NULL OR "
            "last_error ~ '^[A-Z][A-Z0-9_]*(?::[A-Z][A-Z0-9_]*)*$'",
            name="ck_answer_runtime_bindings_error_code",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.tenant_id"],
            name="fk_answer_runtime_bindings_tenant",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "credential_ref"],
            ["secret_records.tenant_id", "secret_records.secret_id"],
            name="fk_answer_runtime_bindings_tenant_credential",
        ),
        sa.PrimaryKeyConstraint("binding_id"),
    )
    op.create_index(
        "uq_answer_runtime_bindings_one_active",
        "answer_runtime_bindings",
        ["tenant_id", "runtime_type"],
        unique=True,
        postgresql_where=sa.text("status = 'ACTIVE'"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_answer_runtime_bindings_one_active",
        table_name="answer_runtime_bindings",
    )
    op.drop_table("answer_runtime_bindings")
