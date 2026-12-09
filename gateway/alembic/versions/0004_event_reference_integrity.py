"""Require tenant context for deployment-scoped event references.

Revision ID: 0004_event_reference_integrity
Revises: 0003_tenant_isolation
Create Date: 2026-08-28
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0004_event_reference_integrity"
down_revision: str | None = "0003_tenant_isolation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_check_constraint(
        "ck_events_deployment_requires_tenant",
        "events",
        "deployment_id IS NULL OR tenant_id IS NOT NULL",
    )
    op.create_check_constraint(
        "ck_events_instance_requires_tenant",
        "events",
        "instance_id IS NULL OR tenant_id IS NOT NULL",
    )


def downgrade() -> None:
    op.drop_constraint("ck_events_instance_requires_tenant", "events", type_="check")
    op.drop_constraint("ck_events_deployment_requires_tenant", "events", type_="check")
