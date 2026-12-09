"""Plan-Item: PILOT-RC; single authoritative BackupRun fact SOT."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

revision = "0027_backup_runs"
down_revision = "0026_once_reminder_runs"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("backup_runs",
        *(sa.Column(name, UUID(as_uuid=True), primary_key=(name == "backup_run_id"), nullable=False)
          for name in ("backup_run_id", "tenant_id", "deployment_id", "target_id")),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("backup_type", sa.String(32), nullable=False),
        sa.Column("size_bytes", sa.BigInteger()),
        sa.Column("restore_point_id", sa.String(64)),
        sa.Column("integrity_check_status", sa.String(32), nullable=False),
        sa.Column("encryption_status", sa.String(32), nullable=False),
        sa.Column("error_class", sa.String(32)), sa.Column("error_code", sa.String(64)),
        sa.Column("source_commit_sha", sa.String(40), nullable=False),
        sa.Column("release", sa.Text(), nullable=False), sa.Column("terminal_digest", sa.String(64)),
        sa.ForeignKeyConstraint(["tenant_id", "deployment_id"], ["deployments.tenant_id", "deployments.deployment_id"], name="fk_backup_run_tenant_deployment"),
        sa.CheckConstraint("backup_type = 'AUTHORITATIVE'", name="ck_backup_run_type"),
        sa.CheckConstraint("status IN ('RUNNING','SUCCEEDED','FAILED')", name="ck_backup_run_status"),
        sa.CheckConstraint("integrity_check_status IN ('PENDING','PASSED','FAILED')", name="ck_backup_run_integrity"),
        sa.CheckConstraint("encryption_status IN ('PENDING','VERIFIED','FAILED')", name="ck_backup_run_encryption"),
        sa.CheckConstraint("size_bytes IS NULL OR size_bytes >= 0", name="ck_backup_run_size"),
        sa.CheckConstraint("finished_at IS NULL OR finished_at >= started_at", name="ck_backup_run_time"),
        sa.CheckConstraint("restore_point_id IS NULL OR restore_point_id ~ '^[0-9a-f]{64}$'", name="ck_backup_run_snapshot"),
        sa.CheckConstraint("terminal_digest IS NULL OR terminal_digest ~ '^[0-9a-f]{64}$'", name="ck_backup_run_digest"),
        sa.CheckConstraint("source_commit_sha ~ '^[0-9a-f]{40}$' AND length(release) > 0", name="ck_backup_run_release"),
        sa.CheckConstraint("(status = 'RUNNING' AND finished_at IS NULL AND restore_point_id IS NULL AND size_bytes IS NULL AND error_class IS NULL AND error_code IS NULL AND terminal_digest IS NULL AND integrity_check_status = 'PENDING' AND encryption_status = 'PENDING') OR (status = 'SUCCEEDED' AND finished_at IS NOT NULL AND restore_point_id IS NOT NULL AND terminal_digest IS NOT NULL AND integrity_check_status = 'PASSED' AND encryption_status = 'VERIFIED' AND error_class IS NULL AND error_code IS NULL) OR (status = 'FAILED' AND finished_at IS NOT NULL AND terminal_digest IS NOT NULL AND error_class IS NOT NULL AND error_code IS NOT NULL AND ((error_class = 'EXECUTION' AND error_code IN ('DUMP_FAILED','SNAPSHOT_FAILED','OPERATOR_FAILED')) OR (error_class = 'INTEGRITY' AND error_code = 'INTEGRITY_FAILED') OR (error_class = 'INTERRUPTED' AND error_code = 'INTERRUPTED')))", name="ck_backup_run_shape"))


def downgrade():
    op.drop_table("backup_runs")
