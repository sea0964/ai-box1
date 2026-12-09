"""Add bounded LINE account-link intents.

Revision ID: 0022_line_account_link_intents
Revises: 0021_nas_smb_source_scope
Create Date: 2026-09-15

V1 account-link sessions are neither backfilled nor extended.  A downgrade is
allowed only while the additive intent table is empty, so a V1-only binary can
never silently discard V2 security state.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0022_line_account_link_intents"
down_revision: str | None = "0021_nas_smb_source_scope"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UUID = postgresql.UUID(as_uuid=True)
INTENTS = "line_account_link_intents"
SESSIONS = "line_account_link_sessions"


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_line_link_sessions_intent_relation",
        SESSIONS,
        [
            "tenant_id",
            "binding_id",
            "user_id",
            "membership_id",
            "link_session_id",
        ],
    )
    op.create_unique_constraint(
        "uq_events_tenant_event",
        "events",
        ["tenant_id", "event_id"],
    )
    op.create_table(
        "line_account_link_intents",
        sa.Column("intent_id", UUID, nullable=False),
        sa.Column("tenant_id", UUID, nullable=False),
        sa.Column("binding_id", UUID, nullable=False),
        sa.Column("protocol_version", sa.String(length=64), nullable=False),
        sa.Column("recovery_generation", sa.BigInteger(), nullable=False),
        sa.Column("handoff_digest", sa.String(length=64), nullable=False),
        sa.Column("source_event_digest", sa.String(length=64), nullable=False),
        sa.Column("subject_commitment", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "cta_dispatch_committed_at", sa.DateTime(timezone=True), nullable=True
        ),
        sa.Column("activation_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ready_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("human_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("absolute_not_after", sa.DateTime(timezone=True), nullable=False),
        sa.Column("target_user_id", UUID, nullable=True),
        sa.Column("target_membership_id", UUID, nullable=True),
        sa.Column("reserved_flow_digest", sa.String(length=64), nullable=True),
        sa.Column("attempt_id", UUID, nullable=True),
        sa.Column("reservation_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "provider_call_started_at", sa.DateTime(timezone=True), nullable=True
        ),
        sa.Column(
            "provider_result_accepted_at", sa.DateTime(timezone=True), nullable=True
        ),
        sa.Column("state", sa.String(length=32), nullable=False),
        sa.Column("reason_code", sa.String(length=160), nullable=True),
        sa.Column("link_session_id", UUID, nullable=True),
        sa.Column("state_version", sa.Integer(), nullable=False),
        sa.Column("audit_event_id", UUID, nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "state IN ('PENDING_DELIVERY', 'PENDING_HUMAN', "
            "'ISSUANCE_RESERVED', 'SESSION_COMMITTED', 'CONSUMED', "
            "'CANCELLED', 'EXPIRED', 'FAILED', 'UNKNOWN')",
            name="ck_line_link_intents_state",
        ),
        sa.CheckConstraint(
            "length(btrim(protocol_version)) > 0 AND recovery_generation > 0",
            name="ck_line_link_intents_source_fields",
        ),
        sa.CheckConstraint(
            "handoff_digest ~ '^[0-9a-f]{64}$' "
            "AND source_event_digest ~ '^[0-9a-f]{64}$' "
            "AND subject_commitment ~ '^[0-9a-f]{64}$' "
            "AND (reserved_flow_digest IS NULL "
            "OR reserved_flow_digest ~ '^[0-9a-f]{64}$')",
            name="ck_line_link_intents_digests",
        ),
        sa.CheckConstraint(
            "(cta_dispatch_committed_at IS NULL "
            "AND activation_expires_at IS NULL) "
            "OR (cta_dispatch_committed_at IS NOT NULL "
            "AND activation_expires_at IS NOT NULL)",
            name="ck_line_link_intents_dispatch_tuple",
        ),
        sa.CheckConstraint(
            "cta_dispatch_committed_at IS NULL OR "
            "(cta_dispatch_committed_at >= created_at "
            "AND cta_dispatch_committed_at <= created_at + interval '15 seconds' "
            "AND activation_expires_at = "
            "cta_dispatch_committed_at + interval '3600 seconds')",
            name="ck_line_link_intents_dispatch_window",
        ),
        sa.CheckConstraint(
            "(ready_at IS NULL AND human_expires_at IS NULL) "
            "OR (ready_at IS NOT NULL AND human_expires_at IS NOT NULL)",
            name="ck_line_link_intents_ready_tuple",
        ),
        sa.CheckConstraint(
            "ready_at IS NULL OR "
            "(cta_dispatch_committed_at IS NOT NULL "
            "AND ready_at >= cta_dispatch_committed_at "
            "AND ready_at < activation_expires_at "
            "AND human_expires_at = ready_at + interval '3600 seconds')",
            name="ck_line_link_intents_ready_window",
        ),
        sa.CheckConstraint(
            "(target_user_id IS NULL AND target_membership_id IS NULL) "
            "OR (target_user_id IS NOT NULL AND target_membership_id IS NOT NULL)",
            name="ck_line_link_intents_target_tuple",
        ),
        sa.CheckConstraint(
            "(reserved_flow_digest IS NULL AND attempt_id IS NULL "
            "AND reservation_at IS NULL) "
            "OR (reserved_flow_digest IS NOT NULL AND attempt_id IS NOT NULL "
            "AND reservation_at IS NOT NULL)",
            name="ck_line_link_intents_reservation_tuple",
        ),
        sa.CheckConstraint(
            "reservation_at IS NULL OR "
            "(ready_at IS NOT NULL "
            "AND target_user_id IS NOT NULL "
            "AND reservation_at >= ready_at "
            "AND reservation_at <= human_expires_at)",
            name="ck_line_link_intents_reservation_window",
        ),
        sa.CheckConstraint(
            "provider_call_started_at IS NULL OR "
            "(reservation_at IS NOT NULL "
            "AND provider_call_started_at >= reservation_at "
            "AND provider_call_started_at <= "
            "reservation_at + interval '5 seconds')",
            name="ck_line_link_intents_provider_start_window",
        ),
        sa.CheckConstraint(
            "provider_result_accepted_at IS NULL OR "
            "(provider_call_started_at IS NOT NULL "
            "AND provider_result_accepted_at >= provider_call_started_at "
            "AND provider_result_accepted_at <= "
            "reservation_at + interval '8 seconds')",
            name="ck_line_link_intents_provider_result_window",
        ),
        sa.CheckConstraint(
            "(provider_result_accepted_at IS NULL AND link_session_id IS NULL) "
            "OR (provider_result_accepted_at IS NOT NULL "
            "AND link_session_id IS NOT NULL)",
            name="ck_line_link_intents_session_tuple",
        ),
        sa.CheckConstraint(
            "absolute_not_after > created_at "
            "AND absolute_not_after <= created_at + interval '7893 seconds'",
            name="ck_line_link_intents_absolute_window",
        ),
        sa.CheckConstraint(
            "state_version > 0",
            name="ck_line_link_intents_state_version",
        ),
        sa.CheckConstraint(
            "(reason_code IS NULL OR "
            "reason_code ~ '^[A-Z][A-Z0-9_]*(?::[A-Z][A-Z0-9_]*)*$') "
            "AND ((state IN ('CANCELLED', 'EXPIRED', 'FAILED', 'UNKNOWN') "
            "AND reason_code IS NOT NULL) "
            "OR (state NOT IN ('CANCELLED', 'EXPIRED', 'FAILED', 'UNKNOWN') "
            "AND reason_code IS NULL))",
            name="ck_line_link_intents_reason_code",
        ),
        sa.CheckConstraint(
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
        sa.ForeignKeyConstraint(
            ["tenant_id", "binding_id"],
            [
                "line_channel_bindings.tenant_id",
                "line_channel_bindings.binding_id",
            ],
            name="fk_line_link_intents_tenant_binding",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "target_membership_id", "target_user_id"],
            [
                "tenant_memberships.tenant_id",
                "tenant_memberships.membership_id",
                "tenant_memberships.user_id",
            ],
            name="fk_line_link_intents_target_membership_user",
        ),
        sa.ForeignKeyConstraint(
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
        sa.ForeignKeyConstraint(
            ["tenant_id", "audit_event_id"],
            ["events.tenant_id", "events.event_id"],
            name="fk_line_link_intents_audit_event",
        ),
        sa.PrimaryKeyConstraint("intent_id"),
    )
    op.create_index(
        "uq_line_link_intents_handoff_digest",
        INTENTS,
        ["handoff_digest"],
        unique=True,
    )
    op.create_index(
        "uq_line_link_intents_source_event_digest",
        INTENTS,
        ["source_event_digest"],
        unique=True,
    )
    op.create_index(
        "uq_line_link_intents_attempt_id",
        INTENTS,
        ["attempt_id"],
        unique=True,
        postgresql_where=sa.text("attempt_id IS NOT NULL"),
    )
    op.create_index(
        "uq_line_link_intents_reserved_flow_digest",
        INTENTS,
        ["reserved_flow_digest"],
        unique=True,
        postgresql_where=sa.text("reserved_flow_digest IS NOT NULL"),
    )
    op.create_index(
        "uq_line_link_intents_one_live_subject",
        INTENTS,
        ["tenant_id", "binding_id", "subject_commitment"],
        unique=True,
        postgresql_where=sa.text(
            "state IN ('PENDING_DELIVERY', 'PENDING_HUMAN', "
            "'ISSUANCE_RESERVED', 'SESSION_COMMITTED')"
        ),
    )
    op.create_index(
        "ix_line_link_intents_absolute_not_after",
        INTENTS,
        ["absolute_not_after"],
    )
    op.create_index(
        "ix_line_link_intents_tenant_binding",
        INTENTS,
        ["tenant_id", "binding_id"],
    )
    op.create_index(
        "ix_line_link_intents_target_membership_user",
        INTENTS,
        ["tenant_id", "target_membership_id", "target_user_id"],
        postgresql_where=sa.text(
            "target_membership_id IS NOT NULL AND target_user_id IS NOT NULL"
        ),
    )
    op.create_index(
        "ix_line_link_intents_completion_session",
        INTENTS,
        [
            "tenant_id",
            "binding_id",
            "target_user_id",
            "target_membership_id",
            "link_session_id",
        ],
        postgresql_where=sa.text("link_session_id IS NOT NULL"),
    )
    op.create_index(
        "ix_line_link_intents_audit_event",
        INTENTS,
        ["tenant_id", "audit_event_id"],
        postgresql_where=sa.text("audit_event_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.execute(
        sa.text(
            "LOCK TABLE line_account_link_intents IN ACCESS EXCLUSIVE MODE"
        )
    )
    op.execute(
        sa.text(
            """
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM line_account_link_intents) THEN
                    RAISE EXCEPTION USING MESSAGE =
                        'cannot downgrade while ' ||
                        'line_account_link_intents contains rows';
                END IF;
            END
            $$
            """
        )
    )
    op.drop_table("line_account_link_intents")
    op.drop_constraint(
        "uq_line_link_sessions_intent_relation",
        SESSIONS,
        type_="unique",
    )
    op.drop_constraint(
        "uq_events_tenant_event",
        "events",
        type_="unique",
    )
