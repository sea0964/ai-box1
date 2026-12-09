"""Dedicated NAS source policy and exact grant provenance.

Plan-Item: DEMO-NAS
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0024_nas_source_acl_policy"
down_revision = "0023_line_cross_identity_rebind"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_documents_source_identity",
        "documents",
        ["tenant_id", "source_id", "document_id"],
    )
    op.create_unique_constraint(
        "uq_acl_exact_document_identity",
        "knowledge_acl_entries",
        ["tenant_id", "acl_entry_id", "document_id"],
    )
    op.create_table(
        "knowledge_source_acl_policies",
        sa.Column("policy_id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", UUID(as_uuid=True), nullable=False),
        sa.Column("source_id", UUID(as_uuid=True), nullable=False),
        sa.Column("policy_version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("legacy_resolution", sa.String(64), nullable=False),
        sa.Column("created_by_membership_id", UUID(as_uuid=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("activated_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(
            ["tenant_id", "source_id"],
            ["knowledge_sources.tenant_id", "knowledge_sources.source_id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "created_by_membership_id"],
            ["tenant_memberships.tenant_id", "tenant_memberships.membership_id"],
        ),
        sa.UniqueConstraint(
            "tenant_id", "source_id", "policy_id", name="uq_source_policy_identity"
        ),
        sa.UniqueConstraint(
            "tenant_id", "source_id", "policy_version", name="uq_source_policy_version"
        ),
        sa.UniqueConstraint(
            "tenant_id", "policy_id", name="uq_source_policy_tenant_identity"
        ),
        sa.CheckConstraint(
            "policy_version > 0", name="ck_source_policy_positive_version"
        ),
        sa.CheckConstraint(
            "status IN ('DRAFT','ACTIVE','SUPERSEDED','REVOKED')",
            name="ck_source_policy_status",
        ),
        sa.CheckConstraint(
            "legacy_resolution IN ('NONE','SUPERSEDE_ALL_CURRENT_SOURCE_DOCUMENT_ACLS')",
            name="ck_source_policy_legacy_resolution",
        ),
    )
    op.create_index(
        "uq_source_policy_one_draft",
        "knowledge_source_acl_policies",
        ["tenant_id", "source_id"],
        unique=True,
        postgresql_where=sa.text("status = 'DRAFT'"),
    )
    op.create_index(
        "uq_source_policy_one_effective",
        "knowledge_source_acl_policies",
        ["tenant_id", "source_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('ACTIVE','REVOKED')"),
    )
    op.create_table(
        "knowledge_source_acl_policy_subjects",
        sa.Column("subject_id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", UUID(as_uuid=True), nullable=False),
        sa.Column("policy_id", UUID(as_uuid=True), nullable=False),
        sa.Column("subject_type", sa.String(32), nullable=False),
        sa.Column("membership_id", UUID(as_uuid=True)),
        sa.Column("department_id", UUID(as_uuid=True)),
        sa.Column("role_id", UUID(as_uuid=True)),
        sa.ForeignKeyConstraint(
            ["tenant_id", "policy_id"],
            [
                "knowledge_source_acl_policies.tenant_id",
                "knowledge_source_acl_policies.policy_id",
            ],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "membership_id"],
            ["tenant_memberships.tenant_id", "tenant_memberships.membership_id"],
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "department_id"],
            ["departments.tenant_id", "departments.department_id"],
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "role_id"], ["roles.tenant_id", "roles.role_id"]
        ),
        sa.CheckConstraint(
            "(subject_type='MEMBERSHIP' AND membership_id IS NOT NULL AND department_id IS NULL AND role_id IS NULL) OR "
            "(subject_type='DEPARTMENT' AND membership_id IS NULL AND department_id IS NOT NULL AND role_id IS NULL) OR "
            "(subject_type='ROLE' AND membership_id IS NULL AND department_id IS NULL AND role_id IS NOT NULL)",
            name="ck_source_policy_subject_shape",
        ),
    )
    for column in ("membership_id", "department_id", "role_id"):
        op.create_index(
            f"uq_source_policy_subject_{column}",
            "knowledge_source_acl_policy_subjects",
            ["tenant_id", "policy_id", column],
            unique=True,
            postgresql_where=sa.text(f"{column} IS NOT NULL"),
        )
    op.create_table(
        "knowledge_source_acl_grant_provenance",
        sa.Column("provenance_id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", UUID(as_uuid=True), nullable=False),
        sa.Column("source_id", UUID(as_uuid=True), nullable=False),
        sa.Column("policy_id", UUID(as_uuid=True), nullable=False),
        sa.Column("document_id", UUID(as_uuid=True), nullable=False),
        sa.Column("acl_entry_id", UUID(as_uuid=True), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "source_id", "policy_id"],
            [
                "knowledge_source_acl_policies.tenant_id",
                "knowledge_source_acl_policies.source_id",
                "knowledge_source_acl_policies.policy_id",
            ],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "source_id", "document_id"],
            ["documents.tenant_id", "documents.source_id", "documents.document_id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "acl_entry_id", "document_id"],
            [
                "knowledge_acl_entries.tenant_id",
                "knowledge_acl_entries.acl_entry_id",
                "knowledge_acl_entries.document_id",
            ],
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "tenant_id", "acl_entry_id", name="uq_source_policy_acl_provenance"
        ),
        sa.CheckConstraint(
            "kind IN ('SOURCE_POLICY_MANAGED','LEGACY_SUPERSEDED')",
            name="ck_source_policy_provenance_kind",
        ),
    )


def downgrade() -> None:
    # A downgrade cannot silently re-enable KB fallback for an effective policy.
    op.execute(
        sa.text("""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM knowledge_source_acl_policies
                     WHERE status IN ('ACTIVE','REVOKED')) THEN
            RAISE EXCEPTION 'cannot downgrade effective NAS source ACL authority';
          END IF;
        END $$;
    """)
    )
    op.drop_table("knowledge_source_acl_grant_provenance")
    op.drop_table("knowledge_source_acl_policy_subjects")
    op.drop_table("knowledge_source_acl_policies")
    op.drop_constraint(
        "uq_acl_exact_document_identity", "knowledge_acl_entries", type_="unique"
    )
    op.drop_constraint("uq_documents_source_identity", "documents", type_="unique")
