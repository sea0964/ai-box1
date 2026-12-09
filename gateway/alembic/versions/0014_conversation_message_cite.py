"""Add tenant-safe Conversation, Message and Historical Citation Product state.

Revision ID: 0014_conversation_message_cite
Revises: 0013_document_cleanup
Create Date: 2026-08-31
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0014_conversation_message_cite"
down_revision: str | None = "0013_document_cleanup"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UUID = postgresql.UUID(as_uuid=True)
JSONB = postgresql.JSONB(astext_type=sa.Text())


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_documents_tenant_document_source",
        "documents",
        ["tenant_id", "document_id", "source_id"],
    )

    op.create_table(
        "conversations",
        sa.Column("conversation_id", UUID, nullable=False),
        sa.Column("tenant_id", UUID, nullable=False),
        sa.Column("owner_membership_id", UUID, nullable=False),
        sa.Column("origin_channel", sa.String(length=32), nullable=False),
        sa.Column("visibility", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "origin_channel IN ('WEB', 'LINE')",
            name="ck_conversations_origin_channel",
        ),
        sa.CheckConstraint(
            "visibility = 'OWNER_ONLY'",
            name="ck_conversations_visibility",
        ),
        sa.CheckConstraint(
            "status IN ('ACTIVE', 'ARCHIVED')",
            name="ck_conversations_status",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.tenant_id"],
            name="fk_conversations_tenant",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "owner_membership_id"],
            ["tenant_memberships.tenant_id", "tenant_memberships.membership_id"],
            name="fk_conversations_tenant_owner",
        ),
        sa.PrimaryKeyConstraint("conversation_id"),
        sa.UniqueConstraint(
            "tenant_id",
            "conversation_id",
            name="uq_conversations_tenant_conversation",
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "conversation_id",
            "owner_membership_id",
            name="uq_conversations_tenant_conversation_owner",
        ),
    )
    op.create_index(
        "ix_conversations_owner_status",
        "conversations",
        ["tenant_id", "owner_membership_id", "status", "updated_at"],
    )

    op.create_table(
        "messages",
        sa.Column("message_id", UUID, nullable=False),
        sa.Column("tenant_id", UUID, nullable=False),
        sa.Column("conversation_id", UUID, nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("role", sa.String(length=32), nullable=False),
        sa.Column("membership_id", UUID, nullable=True),
        sa.Column("channel", sa.String(length=32), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("answer_status", sa.String(length=32), nullable=True),
        sa.Column("trace_id", sa.String(length=128), nullable=False),
        sa.Column(
            "runtime_metadata_json",
            JSONB,
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("ordinal > 0", name="ck_messages_ordinal_positive"),
        sa.CheckConstraint(
            "role IN ('USER', 'ASSISTANT')",
            name="ck_messages_role",
        ),
        sa.CheckConstraint(
            "channel IN ('WEB', 'LINE')",
            name="ck_messages_channel",
        ),
        sa.CheckConstraint(
            "(role = 'USER' AND membership_id IS NOT NULL "
            "AND answer_status IS NULL) OR "
            "(role = 'ASSISTANT' AND membership_id IS NULL "
            "AND answer_status IS NOT NULL)",
            name="ck_messages_role_shape",
        ),
        sa.CheckConstraint(
            "answer_status IS NULL OR answer_status IN "
            "('ANSWERED', 'PARTIAL', 'UNVERIFIED', 'NO_SOURCE', "
            "'TOOL_FAILED', 'DENIED', 'UNANSWERED')",
            name="ck_messages_answer_status",
        ),
        sa.CheckConstraint(
            "length(btrim(content)) > 0",
            name="ck_messages_content_nonempty",
        ),
        sa.CheckConstraint(
            "length(btrim(trace_id)) > 0",
            name="ck_messages_trace_nonempty",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(runtime_metadata_json) = 'object'",
            name="ck_messages_runtime_metadata_object",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "conversation_id"],
            ["conversations.tenant_id", "conversations.conversation_id"],
            name="fk_messages_tenant_conversation",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "membership_id"],
            ["tenant_memberships.tenant_id", "tenant_memberships.membership_id"],
            name="fk_messages_tenant_membership",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "conversation_id", "membership_id"],
            [
                "conversations.tenant_id",
                "conversations.conversation_id",
                "conversations.owner_membership_id",
            ],
            name="fk_messages_conversation_owner",
        ),
        sa.PrimaryKeyConstraint("message_id"),
        sa.UniqueConstraint(
            "tenant_id",
            "message_id",
            name="uq_messages_tenant_message",
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "message_id",
            "role",
            name="uq_messages_tenant_message_role",
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "conversation_id",
            "ordinal",
            name="uq_messages_conversation_ordinal",
        ),
    )
    op.create_index(
        "ix_messages_tenant_trace",
        "messages",
        ["tenant_id", "trace_id"],
    )

    op.create_table(
        "message_citations",
        sa.Column("citation_id", UUID, nullable=False),
        sa.Column("tenant_id", UUID, nullable=False),
        sa.Column("message_id", UUID, nullable=False),
        sa.Column("message_role", sa.String(length=32), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("document_id", UUID, nullable=False),
        sa.Column("document_version_id", UUID, nullable=False),
        sa.Column("source_id", UUID, nullable=True),
        sa.Column("locator_json", JSONB, nullable=False),
        sa.Column("display_snapshot_json", JSONB, nullable=False),
        sa.Column(
            "source_snapshot_json",
            JSONB,
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "message_role = 'ASSISTANT'",
            name="ck_message_citations_assistant",
        ),
        sa.CheckConstraint(
            "ordinal > 0",
            name="ck_message_citations_ordinal_positive",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(locator_json) = 'object'",
            name="ck_message_citations_locator_object",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(display_snapshot_json) = 'object'",
            name="ck_message_citations_display_object",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(source_snapshot_json) = 'object'",
            name="ck_message_citations_source_object",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "message_id", "message_role"],
            ["messages.tenant_id", "messages.message_id", "messages.role"],
            name="fk_message_citations_tenant_message_role",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "document_id"],
            ["documents.tenant_id", "documents.document_id"],
            name="fk_message_citations_tenant_document",
        ),
        sa.ForeignKeyConstraint(
            ["document_id", "document_version_id"],
            ["document_versions.document_id", "document_versions.document_version_id"],
            name="fk_message_citations_document_version",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "source_id"],
            ["knowledge_sources.tenant_id", "knowledge_sources.source_id"],
            name="fk_message_citations_tenant_source",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "document_id", "source_id"],
            ["documents.tenant_id", "documents.document_id", "documents.source_id"],
            name="fk_message_citations_tenant_document_source",
        ),
        sa.PrimaryKeyConstraint("citation_id"),
        sa.UniqueConstraint(
            "tenant_id",
            "message_id",
            "ordinal",
            name="uq_message_citations_message_ordinal",
        ),
    )
    op.create_index(
        "ix_message_citations_document_history",
        "message_citations",
        ["tenant_id", "document_id", "document_version_id"],
    )


def downgrade() -> None:
    op.drop_table("message_citations")
    op.drop_table("messages")
    op.drop_table("conversations")
    op.drop_constraint(
        "uq_documents_tenant_document_source",
        "documents",
        type_="unique",
    )
