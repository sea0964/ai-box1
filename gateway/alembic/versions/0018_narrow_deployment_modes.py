"""Narrow current deployment modes to Cloud Private and On-site.

Revision ID: 0018_narrow_deployment_modes
Revises: 0017_line_link_handoff
Create Date: 2026-09-03

Existing SAAS rows require an explicit future migration decision.  This
migration never rewrites or deletes them implicitly.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0018_narrow_deployment_modes"
down_revision: str | None = "0017_line_link_handoff"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM deployments WHERE deployment_mode = 'SAAS') THEN
            RAISE EXCEPTION 'cannot narrow deployment modes while SAAS deployments exist';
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


def downgrade() -> None:
    op.drop_constraint("ck_deployments_deployment_mode", "deployments", type_="check")
    op.create_check_constraint(
        "ck_deployments_deployment_mode",
        "deployments",
        "deployment_mode IN ('SAAS', 'CUSTOMER_OWNED_CLOUD_PRIVATE', 'ON_SITE')",
    )
