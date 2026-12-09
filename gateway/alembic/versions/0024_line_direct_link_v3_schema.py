"""Review candidate: additive LINE direct-link V3 intent schema.

No V3 service path is enabled by this migration. Historical V1/V2 rows remain
unchanged; downgrade refuses to discard any V3 intent or receipt.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0024_line_direct_link_v3_schema"
down_revision: str | None = "0023_line_cross_identity_rebind"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INTENTS = "line_account_link_intents"

OLD_STATES = (
    "state IN ('PENDING_DELIVERY', 'PENDING_HUMAN', 'ISSUANCE_RESERVED', "
    "'SESSION_COMMITTED', 'CONSUMED', 'CANCELLED', 'EXPIRED', 'FAILED', 'UNKNOWN')"
)
NEW_STATES = (
    "state IN ('PENDING_DELIVERY', 'PENDING_HUMAN', 'ISSUANCE_RESERVED', "
    "'SESSION_COMMITTED', 'CONSUMED', 'PENDING_DIRECT', 'DIRECT_CONSUMED', "
    "'CANCELLED', 'EXPIRED', 'FAILED', 'UNKNOWN')"
)
OLD_SHAPE = (
    "(state = 'PENDING_DELIVERY' AND ready_at IS NULL "
    "AND target_user_id IS NULL AND reservation_at IS NULL) "
    "OR (state = 'PENDING_HUMAN' AND ready_at IS NOT NULL "
    "AND target_user_id IS NULL AND reservation_at IS NULL) "
    "OR (state = 'ISSUANCE_RESERVED' AND reservation_at IS NOT NULL "
    "AND link_session_id IS NULL) "
    "OR (state IN ('SESSION_COMMITTED', 'CONSUMED') "
    "AND link_session_id IS NOT NULL) "
    "OR (state = 'UNKNOWN' AND ((target_user_id IS NULL "
    "AND target_membership_id IS NULL AND reserved_flow_digest IS NULL "
    "AND attempt_id IS NULL AND reservation_at IS NULL "
    "AND provider_call_started_at IS NULL "
    "AND provider_result_accepted_at IS NULL AND link_session_id IS NULL) "
    "OR (target_user_id IS NOT NULL AND target_membership_id IS NOT NULL "
    "AND reserved_flow_digest IS NOT NULL AND attempt_id IS NOT NULL "
    "AND reservation_at IS NOT NULL AND provider_result_accepted_at IS NULL "
    "AND link_session_id IS NULL))) "
    "OR state IN ('CANCELLED', 'EXPIRED', 'FAILED')"
)
NEW_SHAPE = OLD_SHAPE + (
    " OR (state = 'PENDING_DIRECT' AND ready_at IS NOT NULL "
    "AND target_user_id IS NULL AND reservation_at IS NULL "
    "AND link_session_id IS NULL) "
    "OR (state = 'DIRECT_CONSUMED' AND ready_at IS NOT NULL "
    "AND link_session_id IS NULL)"
)
OLD_LIVE = (
    "state IN ('PENDING_DELIVERY', 'PENDING_HUMAN', "
    "'ISSUANCE_RESERVED', 'SESSION_COMMITTED')"
)
NEW_LIVE = (
    "state IN ('PENDING_DELIVERY', 'PENDING_HUMAN', "
    "'ISSUANCE_RESERVED', 'SESSION_COMMITTED', 'PENDING_DIRECT')"
)


def upgrade() -> None:
    op.add_column(
        INTENTS,
        sa.Column("identity_link_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        INTENTS,
        sa.Column("direct_consumed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(INTENTS, sa.Column("notification_state", sa.String(16), nullable=True))
    op.add_column(
        INTENTS,
        sa.Column(
            "direct_identity_provider",
            sa.String(64),
            sa.Computed(
                "CASE WHEN state = 'DIRECT_CONSUMED' THEN 'LINE' ELSE NULL END",
                persisted=True,
            ),
            nullable=True,
        ),
    )
    op.create_unique_constraint(
        "uq_identity_links_link_provider",
        "identity_links",
        ["identity_link_id", "provider"],
    )
    op.create_foreign_key(
        "fk_line_link_intents_direct_identity_link_provider",
        INTENTS,
        "identity_links",
        ["identity_link_id", "direct_identity_provider"],
        ["identity_link_id", "provider"],
    )
    # Validate ownership when the receipt is first completed. A durable receipt
    # retains its historical target user, while the stable LINE link can later
    # move to another user after explicit revoke and rebind (migration 0023).
    # Lock the link to serialize completion against a concurrent reassignment.
    op.execute(
        sa.text(
            """
            CREATE FUNCTION line_direct_intent_completion_owner_guard()
            RETURNS trigger LANGUAGE plpgsql AS $$
            DECLARE linked_user_id uuid;
            BEGIN
                IF NEW.state = 'DIRECT_CONSUMED' AND (
                    TG_OP = 'INSERT' OR OLD.state IS DISTINCT FROM 'DIRECT_CONSUMED'
                    OR OLD.target_user_id IS DISTINCT FROM NEW.target_user_id
                    OR OLD.identity_link_id IS DISTINCT FROM NEW.identity_link_id
                ) THEN
                    SELECT user_id INTO linked_user_id
                    FROM identity_links
                    WHERE identity_link_id = NEW.identity_link_id AND provider = 'LINE'
                    FOR SHARE;
                    IF linked_user_id IS NULL OR linked_user_id IS DISTINCT FROM NEW.target_user_id THEN
                        RAISE EXCEPTION USING
                            ERRCODE = '23503',
                            CONSTRAINT = 'fk_line_link_intents_direct_completion_owner',
                            MESSAGE = 'LINE direct completion owner mismatch';
                    END IF;
                END IF;
                RETURN NEW;
            END
            $$
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE TRIGGER line_direct_intent_completion_owner_guard
            BEFORE INSERT OR UPDATE ON line_account_link_intents
            FOR EACH ROW EXECUTE FUNCTION line_direct_intent_completion_owner_guard()
            """
        )
    )
    op.drop_constraint("ck_line_link_intents_state", INTENTS, type_="check")
    op.create_check_constraint("ck_line_link_intents_state", INTENTS, NEW_STATES)
    op.drop_constraint("ck_line_link_intents_state_shape", INTENTS, type_="check")
    op.create_check_constraint("ck_line_link_intents_state_shape", INTENTS, NEW_SHAPE)
    op.create_check_constraint(
        "ck_line_link_intents_direct_completion",
        INTENTS,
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
    )
    op.drop_index("uq_line_link_intents_one_live_subject", table_name=INTENTS)
    op.create_index(
        "uq_line_link_intents_one_live_subject",
        INTENTS,
        ["tenant_id", "binding_id", "subject_commitment"],
        unique=True,
        postgresql_where=sa.text(NEW_LIVE),
    )


def downgrade() -> None:
    op.execute(sa.text("LOCK TABLE line_account_link_intents IN ACCESS EXCLUSIVE MODE"))
    op.execute(
        sa.text(
            """
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM line_account_link_intents
                    WHERE protocol_version = 'LINE_DIRECT_LINK_V3'
                       OR state IN ('PENDING_DIRECT', 'DIRECT_CONSUMED')
                       OR identity_link_id IS NOT NULL
                       OR direct_consumed_at IS NOT NULL
                       OR notification_state IS NOT NULL
                ) THEN
                    RAISE EXCEPTION USING MESSAGE =
                        'cannot downgrade while LINE direct-link V3 state exists';
                END IF;
            END
            $$
            """
        )
    )
    op.drop_index("uq_line_link_intents_one_live_subject", table_name=INTENTS)
    op.create_index(
        "uq_line_link_intents_one_live_subject",
        INTENTS,
        ["tenant_id", "binding_id", "subject_commitment"],
        unique=True,
        postgresql_where=sa.text(OLD_LIVE),
    )
    op.drop_constraint("ck_line_link_intents_direct_completion", INTENTS, type_="check")
    op.drop_constraint("ck_line_link_intents_state_shape", INTENTS, type_="check")
    op.create_check_constraint("ck_line_link_intents_state_shape", INTENTS, OLD_SHAPE)
    op.drop_constraint("ck_line_link_intents_state", INTENTS, type_="check")
    op.create_check_constraint("ck_line_link_intents_state", INTENTS, OLD_STATES)
    op.execute(sa.text("DROP TRIGGER line_direct_intent_completion_owner_guard ON line_account_link_intents"))
    op.execute(sa.text("DROP FUNCTION line_direct_intent_completion_owner_guard()"))
    op.drop_constraint(
        "fk_line_link_intents_direct_identity_link_provider", INTENTS, type_="foreignkey"
    )
    op.drop_constraint(
        "uq_identity_links_link_provider", "identity_links", type_="unique"
    )
    op.drop_column(INTENTS, "direct_identity_provider")
    op.drop_column(INTENTS, "notification_state")
    op.drop_column(INTENTS, "direct_consumed_at")
    op.drop_column(INTENTS, "identity_link_id")
