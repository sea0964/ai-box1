"""Constrain the formal Manual Upload cleanup lifecycle.

Revision ID: 0013_document_cleanup
Revises: 0012_knowledge_acl
Create Date: 2026-08-31
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0013_document_cleanup"
down_revision: str | None = "0012_knowledge_acl"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_check_constraint(
        "ck_documents_lifecycle_status",
        "documents",
        "lifecycle_status IN ('ACTIVE', 'DELETING', 'DELETED')",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_documents_lifecycle_status",
        "documents",
        type_="check",
    )
