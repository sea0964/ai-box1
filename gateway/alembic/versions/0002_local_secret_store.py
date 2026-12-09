"""Local encrypted SecretStore records.

Revision ID: 0002_local_secret_store
Revises: 0001_sprint0_core
Create Date: 2026-08-28
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002_local_secret_store"
down_revision: str | None = "0001_sprint0_core"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UUID = postgresql.UUID(as_uuid=True)


def upgrade() -> None:
    op.create_table(
        "secret_records",
        sa.Column("secret_id", UUID, nullable=False),
        sa.Column("tenant_id", UUID, nullable=False),
        sa.Column("secret_type", sa.String(length=96), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("key_version", sa.String(length=32), nullable=False),
        sa.Column("ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("data_nonce", sa.LargeBinary(), nullable=False),
        sa.Column("wrapped_dek", sa.LargeBinary(), nullable=False),
        sa.Column("wrap_nonce", sa.LargeBinary(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.tenant_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("secret_id"),
    )
    op.create_index("ix_secret_records_tenant_id", "secret_records", ["tenant_id"], unique=False)
    op.create_index("ix_secret_records_status", "secret_records", ["status"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_secret_records_status", table_name="secret_records")
    op.drop_index("ix_secret_records_tenant_id", table_name="secret_records")
    op.drop_table("secret_records")
