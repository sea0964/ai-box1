"""Add LINE account-linking schema foundation.

Revision ID: 0016_line_linking_foundation
Revises: 0015_answer_runtime_binding
Create Date: 2026-08-31
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0016_line_linking_foundation"
down_revision: str | None = "0015_answer_runtime_binding"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UUID = postgresql.UUID(as_uuid=True)


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_memberships_tenant_membership_user",
        "tenant_memberships",
        ["tenant_id", "membership_id", "user_id"],
    )
    op.create_unique_constraint(
        "uq_identity_links_user_link",
        "identity_links",
        ["user_id", "identity_link_id"],
    )

    op.create_table(
        "line_channel_bindings",
        sa.Column("binding_id", UUID, nullable=False),
        sa.Column("tenant_id", UUID, nullable=False),
        sa.Column("line_provider_id", sa.String(length=255), nullable=False),
        sa.Column("line_channel_id", sa.String(length=255), nullable=False),
        sa.Column("line_destination", sa.String(length=33), nullable=False),
        sa.Column("channel_secret_ref", UUID, nullable=True),
        sa.Column("channel_access_token_ref", UUID, nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("last_validated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(length=160), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('PROVISIONING', 'ACTIVE', 'FAILED', 'RETIRED')",
            name="ck_line_channel_bindings_status",
        ),
        sa.CheckConstraint(
            "length(btrim(line_provider_id)) > 0 "
            "AND length(btrim(line_channel_id)) > 0",
            name="ck_line_channel_bindings_identifiers_nonempty",
        ),
        sa.CheckConstraint(
            "line_destination ~ '^U[0-9a-f]{32}$'",
            name="ck_line_channel_bindings_destination",
        ),
        sa.CheckConstraint(
            "channel_secret_ref IS NULL OR channel_access_token_ref IS NULL "
            "OR channel_secret_ref <> channel_access_token_ref",
            name="ck_line_channel_bindings_credentials_distinct",
        ),
        sa.CheckConstraint(
            "status <> 'ACTIVE' OR "
            "(channel_secret_ref IS NOT NULL "
            "AND channel_access_token_ref IS NOT NULL "
            "AND last_validated_at IS NOT NULL)",
            name="ck_line_channel_bindings_active_complete",
        ),
        sa.CheckConstraint(
            "status <> 'FAILED' OR last_error IS NOT NULL",
            name="ck_line_channel_bindings_failed_error",
        ),
        sa.CheckConstraint(
            "last_error IS NULL OR "
            "last_error ~ '^[A-Z][A-Z0-9_]*(?::[A-Z][A-Z0-9_]*)*$'",
            name="ck_line_channel_bindings_error_code",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.tenant_id"],
            name="fk_line_channel_bindings_tenant",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "channel_secret_ref"],
            ["secret_records.tenant_id", "secret_records.secret_id"],
            name="fk_line_channel_bindings_tenant_secret",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "channel_access_token_ref"],
            ["secret_records.tenant_id", "secret_records.secret_id"],
            name="fk_line_channel_bindings_tenant_access_token",
        ),
        sa.PrimaryKeyConstraint("binding_id"),
        sa.UniqueConstraint(
            "tenant_id",
            "binding_id",
            name="uq_line_channel_bindings_tenant_binding",
        ),
        sa.UniqueConstraint(
            "line_provider_id",
            "line_channel_id",
            name="uq_line_channel_bindings_provider_channel",
        ),
        sa.UniqueConstraint(
            "line_destination",
            name="uq_line_channel_bindings_destination",
        ),
    )
    op.create_index(
        "ix_line_channel_bindings_tenant_status",
        "line_channel_bindings",
        ["tenant_id", "status"],
    )

    op.create_table(
        "line_account_link_sessions",
        sa.Column("link_session_id", UUID, nullable=False),
        sa.Column("tenant_id", UUID, nullable=False),
        sa.Column("binding_id", UUID, nullable=False),
        sa.Column("membership_id", UUID, nullable=False),
        sa.Column("user_id", UUID, nullable=False),
        sa.Column("nonce_digest", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("identity_link_id", UUID, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('PENDING', 'CONSUMED', 'FAILED', 'EXPIRED')",
            name="ck_line_link_sessions_status",
        ),
        sa.CheckConstraint(
            "nonce_digest ~ '^[0-9a-f]{64}$'",
            name="ck_line_link_sessions_nonce_digest",
        ),
        sa.CheckConstraint(
            "expires_at > created_at "
            "AND expires_at <= created_at + interval '15 minutes'",
            name="ck_line_link_sessions_expiry_window",
        ),
        sa.CheckConstraint(
            "completed_at IS NULL OR "
            "(completed_at >= created_at "
            "AND (status <> 'CONSUMED' OR completed_at <= expires_at))",
            name="ck_line_link_sessions_completion_window",
        ),
        sa.CheckConstraint(
            "(status = 'PENDING' AND completed_at IS NULL "
            "AND identity_link_id IS NULL) "
            "OR (status = 'CONSUMED' AND completed_at IS NOT NULL "
            "AND identity_link_id IS NOT NULL) "
            "OR (status IN ('FAILED', 'EXPIRED') "
            "AND completed_at IS NOT NULL AND identity_link_id IS NULL)",
            name="ck_line_link_sessions_state_shape",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "binding_id"],
            [
                "line_channel_bindings.tenant_id",
                "line_channel_bindings.binding_id",
            ],
            name="fk_line_link_sessions_tenant_binding",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "membership_id", "user_id"],
            [
                "tenant_memberships.tenant_id",
                "tenant_memberships.membership_id",
                "tenant_memberships.user_id",
            ],
            name="fk_line_link_sessions_tenant_membership_user",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "identity_link_id"],
            ["identity_links.user_id", "identity_links.identity_link_id"],
            name="fk_line_link_sessions_user_identity_link",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("link_session_id"),
        sa.UniqueConstraint(
            "nonce_digest",
            name="uq_line_link_sessions_nonce_digest",
        ),
    )
    op.create_index(
        "uq_line_link_sessions_one_pending",
        "line_account_link_sessions",
        ["tenant_id", "binding_id", "membership_id"],
        unique=True,
        postgresql_where=sa.text("status = 'PENDING'"),
    )
    op.create_index(
        "ix_line_link_sessions_expiry",
        "line_account_link_sessions",
        ["expires_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_line_link_sessions_expiry",
        table_name="line_account_link_sessions",
    )
    op.drop_index(
        "uq_line_link_sessions_one_pending",
        table_name="line_account_link_sessions",
    )
    op.drop_table("line_account_link_sessions")

    op.drop_index(
        "ix_line_channel_bindings_tenant_status",
        table_name="line_channel_bindings",
    )
    op.drop_table("line_channel_bindings")

    op.drop_constraint(
        "uq_identity_links_user_link",
        "identity_links",
        type_="unique",
    )
    op.drop_constraint(
        "uq_memberships_tenant_membership_user",
        "tenant_memberships",
        type_="unique",
    )
