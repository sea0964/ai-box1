"""Enforce Deployment / Instance lifecycle and health state contracts.

Revision ID: 0008_deploy_instance_states
Revises: 0007_saas_deployment_mode
Create Date: 2026-08-29
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0008_deploy_instance_states"
down_revision: str | None = "0007_saas_deployment_mode"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LIFECYCLE_VALUES = (
    "PROVISIONING",
    "ACTIVE",
    "MAINTENANCE",
    "MIGRATING",
    "SUSPENDED",
    "RETIRED",
)
HEALTH_VALUES = (
    "HEALTHY",
    "WARNING",
    "CRITICAL",
    "OFFLINE",
    "UNKNOWN",
)


def _sql_values(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def upgrade() -> None:
    lifecycle_sql = _sql_values(LIFECYCLE_VALUES)
    health_sql = _sql_values(HEALTH_VALUES)

    op.create_check_constraint(
        "ck_deployments_lifecycle_status",
        "deployments",
        f"lifecycle_status IN ({lifecycle_sql})",
    )
    op.create_check_constraint(
        "ck_deployments_health_status",
        "deployments",
        f"health_status IN ({health_sql})",
    )
    op.create_check_constraint(
        "ck_instances_lifecycle_status",
        "instances",
        f"lifecycle_status IN ({lifecycle_sql})",
    )
    op.create_check_constraint(
        "ck_instances_health_status",
        "instances",
        f"health_status IN ({health_sql})",
    )


def downgrade() -> None:
    op.drop_constraint("ck_instances_health_status", "instances", type_="check")
    op.drop_constraint("ck_instances_lifecycle_status", "instances", type_="check")
    op.drop_constraint("ck_deployments_health_status", "deployments", type_="check")
    op.drop_constraint("ck_deployments_lifecycle_status", "deployments", type_="check")
