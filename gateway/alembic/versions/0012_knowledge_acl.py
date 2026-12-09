"""Add tenant-safe Knowledge READ ACL foundation.

Revision ID: 0012_knowledge_acl
Revises: 0011_runtime_binding
Create Date: 2026-08-31
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0012_knowledge_acl"
down_revision: str | None = "0011_runtime_binding"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UUID = postgresql.UUID(as_uuid=True)


def upgrade() -> None:
    op.create_table(
        "knowledge_acl_entries",
        sa.Column("acl_entry_id", UUID, nullable=False),
        sa.Column("tenant_id", UUID, nullable=False),
        sa.Column("knowledge_base_id", UUID, nullable=False),
        sa.Column("document_id", UUID, nullable=True),
        sa.Column("subject_type", sa.String(length=32), nullable=False),
        sa.Column("membership_id", UUID, nullable=True),
        sa.Column("department_id", UUID, nullable=True),
        sa.Column("role_id", UUID, nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("created_by_membership_id", UUID, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "(subject_type = 'TENANT' AND membership_id IS NULL "
            "AND department_id IS NULL AND role_id IS NULL) OR "
            "(subject_type = 'MEMBERSHIP' AND membership_id IS NOT NULL "
            "AND department_id IS NULL AND role_id IS NULL) OR "
            "(subject_type = 'DEPARTMENT' AND membership_id IS NULL "
            "AND department_id IS NOT NULL AND role_id IS NULL) OR "
            "(subject_type = 'ROLE' AND membership_id IS NULL "
            "AND department_id IS NULL AND role_id IS NOT NULL)",
            name="ck_knowledge_acl_subject_shape",
        ),
        sa.CheckConstraint(
            "status IN ('ACTIVE', 'REVOKED')",
            name="ck_knowledge_acl_status",
        ),
        sa.CheckConstraint(
            "(status = 'ACTIVE' AND revoked_at IS NULL) OR "
            "(status = 'REVOKED' AND revoked_at IS NOT NULL)",
            name="ck_knowledge_acl_revocation_state",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "knowledge_base_id"],
            ["knowledge_bases.tenant_id", "knowledge_bases.knowledge_base_id"],
            name="fk_knowledge_acl_tenant_base",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "knowledge_base_id", "document_id"],
            ["documents.tenant_id", "documents.knowledge_base_id", "documents.document_id"],
            name="fk_knowledge_acl_tenant_document",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "membership_id"],
            ["tenant_memberships.tenant_id", "tenant_memberships.membership_id"],
            name="fk_knowledge_acl_tenant_membership",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "department_id"],
            ["departments.tenant_id", "departments.department_id"],
            name="fk_knowledge_acl_tenant_department",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "role_id"],
            ["roles.tenant_id", "roles.role_id"],
            name="fk_knowledge_acl_tenant_role",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "created_by_membership_id"],
            ["tenant_memberships.tenant_id", "tenant_memberships.membership_id"],
            name="fk_knowledge_acl_tenant_actor",
        ),
        sa.PrimaryKeyConstraint("acl_entry_id"),
    )
    op.create_index(
        "ix_knowledge_acl_resource",
        "knowledge_acl_entries",
        ["tenant_id", "knowledge_base_id", "document_id", "status"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_knowledge_acl_resource",
        table_name="knowledge_acl_entries",
    )
    op.drop_table("knowledge_acl_entries")
