"""Bind document creator identity to tenant membership.

Revision ID: 0005_document_creator_membership
Revises: 0004_event_reference_integrity
Create Date: 2026-08-28
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005_document_creator_membership"
down_revision: str | None = "0004_event_reference_integrity"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UUID = postgresql.UUID(as_uuid=True)


def upgrade() -> None:
    op.add_column("documents", sa.Column("created_by_membership_id", UUID, nullable=True))

    # Existing creator records must resolve to the creator's membership in the same tenant.
    # tenant_memberships has a unique (tenant_id, user_id), so this mapping is deterministic.
    op.execute(
        """
        UPDATE documents d
        SET created_by_membership_id = m.membership_id
        FROM tenant_memberships m
        WHERE d.created_by_user_id IS NOT NULL
          AND d.tenant_id = m.tenant_id
          AND d.created_by_user_id = m.user_id
        """
    )

    op.execute(
        """
        DO $$
        BEGIN
          IF EXISTS (
            SELECT 1
            FROM documents
            WHERE created_by_user_id IS NOT NULL
              AND created_by_membership_id IS NULL
          ) THEN
            RAISE EXCEPTION 'document creator cannot be mapped to a membership in the same tenant';
          END IF;
        END $$;
        """
    )

    op.create_foreign_key(
        "fk_documents_tenant_creator_membership",
        "documents",
        "tenant_memberships",
        ["tenant_id", "created_by_membership_id"],
        ["tenant_id", "membership_id"],
        ondelete="RESTRICT",
    )

    op.drop_constraint("documents_created_by_user_id_fkey", "documents", type_="foreignkey")
    op.drop_column("documents", "created_by_user_id")


def downgrade() -> None:
    op.add_column("documents", sa.Column("created_by_user_id", UUID, nullable=True))
    op.execute(
        """
        UPDATE documents d
        SET created_by_user_id = m.user_id
        FROM tenant_memberships m
        WHERE d.tenant_id = m.tenant_id
          AND d.created_by_membership_id = m.membership_id
        """
    )
    op.create_foreign_key(
        "documents_created_by_user_id_fkey",
        "documents",
        "users",
        ["created_by_user_id"],
        ["user_id"],
        ondelete="SET NULL",
    )
    op.drop_constraint("fk_documents_tenant_creator_membership", "documents", type_="foreignkey")
    op.drop_column("documents", "created_by_membership_id")
