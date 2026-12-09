"""Add deployment identity and database-enforced tenant isolation.

Revision ID: 0003_tenant_isolation
Revises: 0002_local_secret_store
Create Date: 2026-08-28
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003_tenant_isolation"
down_revision: str | None = "0002_local_secret_store"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UUID = postgresql.UUID(as_uuid=True)


def _assert_existing_tenant_links_are_safe() -> None:
    op.execute(
        """
        DO $$
        BEGIN
          IF EXISTS (
            SELECT 1
            FROM tenant_memberships m
            JOIN departments d ON d.department_id = m.department_id
            WHERE m.department_id IS NOT NULL AND m.tenant_id <> d.tenant_id
          ) THEN
            RAISE EXCEPTION 'cross-tenant tenant_memberships.department_id detected';
          END IF;

          IF EXISTS (
            SELECT 1
            FROM membership_roles mr
            JOIN tenant_memberships m ON m.membership_id = mr.membership_id
            JOIN roles r ON r.role_id = mr.role_id
            WHERE m.tenant_id <> r.tenant_id
          ) THEN
            RAISE EXCEPTION 'cross-tenant membership_roles detected';
          END IF;

          IF EXISTS (
            SELECT 1
            FROM knowledge_sources s
            JOIN knowledge_bases kb ON kb.knowledge_base_id = s.knowledge_base_id
            WHERE s.tenant_id <> kb.tenant_id
          ) THEN
            RAISE EXCEPTION 'cross-tenant knowledge_sources.knowledge_base_id detected';
          END IF;

          IF EXISTS (
            SELECT 1
            FROM documents d
            JOIN knowledge_bases kb ON kb.knowledge_base_id = d.knowledge_base_id
            WHERE d.tenant_id <> kb.tenant_id
          ) THEN
            RAISE EXCEPTION 'cross-tenant documents.knowledge_base_id detected';
          END IF;

          IF EXISTS (
            SELECT 1
            FROM documents d
            JOIN knowledge_sources s ON s.source_id = d.source_id
            WHERE d.source_id IS NOT NULL AND d.tenant_id <> s.tenant_id
          ) THEN
            RAISE EXCEPTION 'cross-tenant documents.source_id detected';
          END IF;
        END $$;
        """
    )


def upgrade() -> None:
    _assert_existing_tenant_links_are_safe()

    op.create_table(
        "deployments",
        sa.Column("deployment_id", UUID, nullable=False),
        sa.Column("tenant_id", UUID, nullable=False),
        sa.Column("deployment_mode", sa.String(length=64), nullable=False),
        sa.Column("environment", sa.String(length=32), nullable=False),
        sa.Column("lifecycle_status", sa.String(length=32), nullable=False),
        sa.Column("health_status", sa.String(length=32), nullable=False),
        sa.Column("platform_version", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.tenant_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("deployment_id"),
        sa.UniqueConstraint("tenant_id", "deployment_id", name="uq_deployments_tenant_deployment"),
    )

    op.create_table(
        "instances",
        sa.Column("instance_id", UUID, nullable=False),
        sa.Column("tenant_id", UUID, nullable=False),
        sa.Column("deployment_id", UUID, nullable=False),
        sa.Column("instance_type", sa.String(length=32), nullable=False),
        sa.Column("hostname", sa.String(length=255), nullable=True),
        sa.Column("runtime_role", sa.String(length=64), nullable=False),
        sa.Column("lifecycle_status", sa.String(length=32), nullable=False),
        sa.Column("health_status", sa.String(length=32), nullable=False),
        sa.Column("gateway_version", sa.String(length=64), nullable=True),
        sa.Column("last_heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("external_resource_ref", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "deployment_id"],
            ["deployments.tenant_id", "deployments.deployment_id"],
            name="fk_instances_tenant_deployment",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("instance_id"),
        sa.UniqueConstraint("tenant_id", "instance_id", name="uq_instances_tenant_instance"),
    )

    op.create_unique_constraint(
        "uq_departments_tenant_department", "departments", ["tenant_id", "department_id"]
    )
    op.create_unique_constraint("uq_roles_tenant_role", "roles", ["tenant_id", "role_id"])
    op.create_unique_constraint(
        "uq_memberships_tenant_membership", "tenant_memberships", ["tenant_id", "membership_id"]
    )
    op.create_unique_constraint(
        "uq_knowledge_bases_tenant_base", "knowledge_bases", ["tenant_id", "knowledge_base_id"]
    )
    op.create_unique_constraint(
        "uq_knowledge_sources_tenant_source", "knowledge_sources", ["tenant_id", "source_id"]
    )
    op.create_unique_constraint("uq_documents_tenant_document", "documents", ["tenant_id", "document_id"])
    op.create_unique_constraint(
        "uq_document_versions_document_version",
        "document_versions",
        ["document_id", "document_version_id"],
    )

    op.drop_constraint("tenant_memberships_department_id_fkey", "tenant_memberships", type_="foreignkey")
    op.create_foreign_key(
        "fk_memberships_tenant_department",
        "tenant_memberships",
        "departments",
        ["tenant_id", "department_id"],
        ["tenant_id", "department_id"],
    )

    op.add_column("membership_roles", sa.Column("tenant_id", UUID, nullable=True))
    op.execute(
        """
        UPDATE membership_roles mr
        SET tenant_id = m.tenant_id
        FROM tenant_memberships m
        WHERE m.membership_id = mr.membership_id
        """
    )
    op.alter_column("membership_roles", "tenant_id", nullable=False)
    op.drop_constraint("membership_roles_pkey", "membership_roles", type_="primary")
    op.drop_constraint("membership_roles_membership_id_fkey", "membership_roles", type_="foreignkey")
    op.drop_constraint("membership_roles_role_id_fkey", "membership_roles", type_="foreignkey")
    op.create_primary_key(
        "membership_roles_pkey", "membership_roles", ["tenant_id", "membership_id", "role_id"]
    )
    op.create_foreign_key(
        "fk_membership_roles_tenant_membership",
        "membership_roles",
        "tenant_memberships",
        ["tenant_id", "membership_id"],
        ["tenant_id", "membership_id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_membership_roles_tenant_role",
        "membership_roles",
        "roles",
        ["tenant_id", "role_id"],
        ["tenant_id", "role_id"],
        ondelete="CASCADE",
    )

    op.drop_constraint("knowledge_sources_knowledge_base_id_fkey", "knowledge_sources", type_="foreignkey")
    op.create_foreign_key(
        "fk_knowledge_sources_tenant_base",
        "knowledge_sources",
        "knowledge_bases",
        ["tenant_id", "knowledge_base_id"],
        ["tenant_id", "knowledge_base_id"],
        ondelete="CASCADE",
    )

    op.drop_constraint("documents_knowledge_base_id_fkey", "documents", type_="foreignkey")
    op.drop_constraint("documents_source_id_fkey", "documents", type_="foreignkey")
    op.create_foreign_key(
        "fk_documents_tenant_base",
        "documents",
        "knowledge_bases",
        ["tenant_id", "knowledge_base_id"],
        ["tenant_id", "knowledge_base_id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_documents_tenant_source",
        "documents",
        "knowledge_sources",
        ["tenant_id", "source_id"],
        ["tenant_id", "source_id"],
    )

    op.alter_column("documents", "status", new_column_name="lifecycle_status")
    op.add_column("documents", sa.Column("active_document_version_id", UUID, nullable=True))
    op.create_foreign_key(
        "fk_documents_active_version",
        "documents",
        "document_versions",
        ["document_id", "active_document_version_id"],
        ["document_id", "document_version_id"],
    )

    op.add_column("events", sa.Column("deployment_id", UUID, nullable=True))
    op.add_column("events", sa.Column("instance_id", UUID, nullable=True))
    op.add_column("events", sa.Column("correlation_id", sa.String(length=128), nullable=True))
    op.create_index("ix_events_deployment_id", "events", ["deployment_id"], unique=False)
    op.create_index("ix_events_instance_id", "events", ["instance_id"], unique=False)
    op.create_index("ix_events_correlation_id", "events", ["correlation_id"], unique=False)
    op.create_foreign_key(
        "fk_events_tenant_deployment",
        "events",
        "deployments",
        ["tenant_id", "deployment_id"],
        ["tenant_id", "deployment_id"],
    )
    op.create_foreign_key(
        "fk_events_tenant_instance",
        "events",
        "instances",
        ["tenant_id", "instance_id"],
        ["tenant_id", "instance_id"],
    )


def downgrade() -> None:
    op.drop_constraint("fk_events_tenant_instance", "events", type_="foreignkey")
    op.drop_constraint("fk_events_tenant_deployment", "events", type_="foreignkey")
    op.drop_index("ix_events_correlation_id", table_name="events")
    op.drop_index("ix_events_instance_id", table_name="events")
    op.drop_index("ix_events_deployment_id", table_name="events")
    op.drop_column("events", "correlation_id")
    op.drop_column("events", "instance_id")
    op.drop_column("events", "deployment_id")

    op.drop_constraint("fk_documents_active_version", "documents", type_="foreignkey")
    op.drop_column("documents", "active_document_version_id")
    op.alter_column("documents", "lifecycle_status", new_column_name="status")

    op.drop_constraint("fk_documents_tenant_source", "documents", type_="foreignkey")
    op.drop_constraint("fk_documents_tenant_base", "documents", type_="foreignkey")
    op.create_foreign_key(
        "documents_source_id_fkey",
        "documents",
        "knowledge_sources",
        ["source_id"],
        ["source_id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        "documents_knowledge_base_id_fkey",
        "documents",
        "knowledge_bases",
        ["knowledge_base_id"],
        ["knowledge_base_id"],
        ondelete="CASCADE",
    )

    op.drop_constraint("fk_knowledge_sources_tenant_base", "knowledge_sources", type_="foreignkey")
    op.create_foreign_key(
        "knowledge_sources_knowledge_base_id_fkey",
        "knowledge_sources",
        "knowledge_bases",
        ["knowledge_base_id"],
        ["knowledge_base_id"],
        ondelete="CASCADE",
    )

    op.drop_constraint("fk_membership_roles_tenant_role", "membership_roles", type_="foreignkey")
    op.drop_constraint("fk_membership_roles_tenant_membership", "membership_roles", type_="foreignkey")
    op.drop_constraint("membership_roles_pkey", "membership_roles", type_="primary")
    op.create_primary_key("membership_roles_pkey", "membership_roles", ["membership_id", "role_id"])
    op.create_foreign_key(
        "membership_roles_role_id_fkey",
        "membership_roles",
        "roles",
        ["role_id"],
        ["role_id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "membership_roles_membership_id_fkey",
        "membership_roles",
        "tenant_memberships",
        ["membership_id"],
        ["membership_id"],
        ondelete="CASCADE",
    )
    op.drop_column("membership_roles", "tenant_id")

    op.drop_constraint("fk_memberships_tenant_department", "tenant_memberships", type_="foreignkey")
    op.create_foreign_key(
        "tenant_memberships_department_id_fkey",
        "tenant_memberships",
        "departments",
        ["department_id"],
        ["department_id"],
        ondelete="SET NULL",
    )

    op.drop_constraint("uq_document_versions_document_version", "document_versions", type_="unique")
    op.drop_constraint("uq_documents_tenant_document", "documents", type_="unique")
    op.drop_constraint("uq_knowledge_sources_tenant_source", "knowledge_sources", type_="unique")
    op.drop_constraint("uq_knowledge_bases_tenant_base", "knowledge_bases", type_="unique")
    op.drop_constraint("uq_memberships_tenant_membership", "tenant_memberships", type_="unique")
    op.drop_constraint("uq_roles_tenant_role", "roles", type_="unique")
    op.drop_constraint("uq_departments_tenant_department", "departments", type_="unique")

    op.drop_table("instances")
    op.drop_table("deployments")
