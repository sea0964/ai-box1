"""Add default-safe Run-scoped LINE Push Action facts; keep old Run rows valid."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0029_reminder_push_action_facts"
down_revision = "0028_periodic_reminder_schedules"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("reminder_runs", sa.Column("push_action_facts", JSONB()))
    op.add_column("reminder_runs", sa.Column("push_claim_token", UUID(as_uuid=True)))
    op.add_column("reminder_runs", sa.Column("push_claim_expires_at", sa.DateTime(timezone=True)))
    op.add_column("reminder_runs", sa.Column("push_next_attempt_at", sa.DateTime(timezone=True)))
    op.add_column("reminder_runs", sa.Column("push_reserved_attempt_count", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("reminder_runs", sa.Column("push_first_reserved_at", sa.DateTime(timezone=True)))
    op.add_column("reminder_runs", sa.Column("push_attempt_history", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")))
    op.create_check_constraint("ck_reminder_push_reserved_count", "reminder_runs", "push_reserved_attempt_count BETWEEN 0 AND 3")
    op.create_check_constraint("ck_reminder_push_history_bound", "reminder_runs", "jsonb_typeof(push_attempt_history) = 'array' AND jsonb_array_length(push_attempt_history) <= 3")
    op.create_check_constraint("ck_reminder_push_claim_pair", "reminder_runs", "(push_claim_token IS NULL) = (push_claim_expires_at IS NULL)")


def downgrade():
    op.execute("ALTER TABLE reminder_runs DROP CONSTRAINT IF EXISTS ck_reminder_push_claim_pair")
    op.drop_constraint("ck_reminder_push_history_bound", "reminder_runs", type_="check")
    op.drop_constraint("ck_reminder_push_reserved_count", "reminder_runs", type_="check")
    for name in ("push_attempt_history", "push_first_reserved_at", "push_reserved_attempt_count",
                 "push_next_attempt_at", "push_claim_expires_at", "push_claim_token", "push_action_facts"):
        op.drop_column("reminder_runs", name)
