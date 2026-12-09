"""Plan-Item: V1-SCHEDULER / V1-REMINDER; bounded once schedules and runs."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0026_once_reminder_runs"
down_revision = "0025_merge_nas_line_v3"
branch_labels = None
depends_on = None


def upgrade():
    uuid = postgresql.UUID(as_uuid=True)
    timestamp = sa.DateTime(timezone=True)
    op.create_table("reminder_schedules",
        sa.Column("reminder_id", uuid, primary_key=True),
        sa.Column("tenant_id", uuid, nullable=False),
        sa.Column("owner_membership_id", uuid, nullable=False),
        sa.Column("reminder_text", sa.Text(), nullable=False),
        sa.Column("timezone", sa.String(128), nullable=False),
        sa.Column("scheduled_for", timestamp, nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("created_at", timestamp, nullable=False),
        sa.Column("updated_at", timestamp, nullable=False),
        sa.UniqueConstraint("tenant_id", "reminder_id", name="uq_reminder_tenant_id"),
        sa.ForeignKeyConstraint(["tenant_id", "owner_membership_id"], ["tenant_memberships.tenant_id", "tenant_memberships.membership_id"], name="fk_reminder_tenant_owner"),
        sa.CheckConstraint("status IN ('SCHEDULED','COMPLETED')", name="ck_reminder_status"),
    )
    op.create_table("reminder_runs",
        sa.Column("run_id", uuid, primary_key=True),
        sa.Column("tenant_id", uuid, nullable=False),
        sa.Column("reminder_id", uuid, nullable=False),
        sa.Column("trigger", sa.String(32), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("idempotency_key", sa.String(160), nullable=False),
        sa.Column("scheduled_for", timestamp, nullable=False),
        sa.Column("started_at", timestamp), sa.Column("finished_at", timestamp),
        sa.Column("execution_attempt", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error_code", sa.String(96)),
        sa.Column("created_at", timestamp, nullable=False), sa.Column("updated_at", timestamp, nullable=False),
        sa.ForeignKeyConstraint(["tenant_id", "reminder_id"], ["reminder_schedules.tenant_id", "reminder_schedules.reminder_id"], name="fk_reminder_run_tenant_schedule"),
        sa.UniqueConstraint("tenant_id", "idempotency_key", name="uq_reminder_run_tenant_key"),
        sa.CheckConstraint("trigger IN ('SCHEDULED','MANUAL')", name="ck_reminder_run_trigger"),
        sa.CheckConstraint("status IN ('PENDING','SUCCEEDED','FAILED')", name="ck_reminder_run_status"),
    )


def downgrade():
    op.drop_table("reminder_runs")
    op.drop_table("reminder_schedules")
