"""Correct runtime generation and remote object identity.

Revision ID: 0010_runtime_generation_identity
Revises: 0009_sprint1_ingestion
Create Date: 2026-08-30
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010_runtime_generation_identity"
down_revision: str | None = "0009_sprint1_ingestion"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(
        "uq_runtime_mappings_runtime_object",
        "knowledge_runtime_mappings",
        type_="unique",
    )
    op.create_index(
        "uq_runtime_mappings_remote_object",
        "knowledge_runtime_mappings",
        [
            "tenant_id",
            "runtime_type",
            "runtime_dataset_id",
            "runtime_document_id",
        ],
        unique=True,
        postgresql_where=sa.text(
            "runtime_dataset_id IS NOT NULL AND runtime_document_id IS NOT NULL"
        ),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_runtime_mappings_remote_object",
        table_name="knowledge_runtime_mappings",
    )
    op.create_unique_constraint(
        "uq_runtime_mappings_runtime_object",
        "knowledge_runtime_mappings",
        ["tenant_id", "runtime_type", "runtime_generation_id"],
    )
