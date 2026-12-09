"""Restrict deployment mode to current formal delivery values.

Revision ID: 0006_deployment_mode_constraint
Revises: 0005_document_creator_membership
Create Date: 2026-08-28
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0006_deployment_mode_constraint"
down_revision: str | None = "0005_document_creator_membership"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_check_constraint(
        "ck_deployments_deployment_mode",
        "deployments",
        "deployment_mode IN ('CUSTOMER_OWNED_CLOUD_PRIVATE', 'ON_SITE')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_deployments_deployment_mode", "deployments", type_="check")
