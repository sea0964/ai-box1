"""Persist bounded recurring Reminder rules and permanent scheduled occurrence identity."""

from alembic import op
import sqlalchemy as sa


revision = "0028_periodic_reminder_schedules"
down_revision = "0027_backup_runs"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("reminder_schedules", sa.Column("mode", sa.String(16), nullable=False, server_default="ONCE"))
    op.add_column("reminder_schedules", sa.Column("local_time", sa.String(5)))
    op.add_column("reminder_schedules", sa.Column("weekday", sa.Integer()))
    op.add_column("reminder_schedules", sa.Column("monthday", sa.Integer()))
    op.add_column("reminder_schedules", sa.Column("cron_expression", sa.String(256)))
    op.add_column("reminder_schedules", sa.Column("next_run_at", sa.DateTime(timezone=True)))
    op.add_column("reminder_schedules", sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.create_check_constraint(
        "ck_reminder_recurrence_shape", "reminder_schedules",
        "(mode = 'ONCE' AND local_time IS NULL AND weekday IS NULL AND monthday IS NULL AND cron_expression IS NULL) OR "
        "(mode = 'DAILY' AND local_time IS NOT NULL AND weekday IS NULL AND monthday IS NULL AND cron_expression IS NULL) OR "
        "(mode = 'WEEKLY' AND local_time IS NOT NULL AND weekday IS NOT NULL AND weekday BETWEEN 0 AND 6 AND monthday IS NULL AND cron_expression IS NULL) OR "
        "(mode = 'MONTHLY' AND local_time IS NOT NULL AND weekday IS NULL AND monthday IS NOT NULL AND monthday BETWEEN 1 AND 31 AND cron_expression IS NULL) OR "
        "(mode = 'CRON' AND local_time IS NULL AND weekday IS NULL AND monthday IS NULL AND cron_expression IS NOT NULL)",
    )
    # A duplicate already in Product history aborts the migration; never erase it.
    op.create_index(
        "uq_reminder_run_scheduled_occurrence", "reminder_runs",
        ["tenant_id", "reminder_id", "scheduled_for"], unique=True,
        postgresql_where=sa.text("trigger = 'SCHEDULED'"),
    )
    op.execute(
        "UPDATE reminder_schedules AS schedule SET next_run_at = run.scheduled_for "
        "FROM reminder_runs AS run "
        "WHERE schedule.tenant_id = run.tenant_id AND schedule.reminder_id = run.reminder_id "
        "AND schedule.status = 'SCHEDULED' AND run.trigger = 'SCHEDULED' AND run.status = 'PENDING'"
    )


def downgrade():
    op.drop_index("uq_reminder_run_scheduled_occurrence", table_name="reminder_runs")
    op.drop_constraint("ck_reminder_recurrence_shape", "reminder_schedules", type_="check")
    for name in ("enabled", "next_run_at", "cron_expression", "monthday", "weekday", "local_time", "mode"):
        op.drop_column("reminder_schedules", name)
