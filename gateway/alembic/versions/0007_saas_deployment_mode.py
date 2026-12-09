"""Reserve SaaS as the third formal deployment mode.

Revision ID: 0007_saas_deployment_mode
Revises: 0006_deployment_mode_constraint
Create Date: 2026-08-28
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0007_saas_deployment_mode"
down_revision: str | None = "0006_deployment_mode_constraint"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint("ck_deployments_deployment_mode", "deployments", type_="check")
    op.create_check_constraint(
        "ck_deployments_deployment_mode",
        "deployments",
        "deployment_mode IN ('SAAS', 'CUSTOMER_OWNED_CLOUD_PRIVATE', 'ON_SITE')",
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM deployments WHERE deployment_mode = 'SAAS') THEN
            RAISE EXCEPTION 'cannot downgrade while SAAS deployments exist';
          END IF;
        END $$;
        """
    )
    op.drop_constraint("ck_deployments_deployment_mode", "deployments", type_="check")
    op.create_check_constraint(
        "ck_deployments_deployment_mode",
        "deployments",
        "deployment_mode IN ('CUSTOMER_OWNED_CLOUD_PRIVATE', 'ON_SITE')",
    )
