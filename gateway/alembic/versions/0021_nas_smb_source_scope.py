"""Extend external-source constraints for the bounded NAS/SMB Hero slice.

Revision ID: 0021_nas_smb_source_scope
Revises: 0020_external_source_mapping
Create Date: 2026-09-07
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0021_nas_smb_source_scope"
down_revision: str | None = "0020_external_source_mapping"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(
        "ck_source_sync_states_scope_kind",
        "knowledge_source_sync_states",
        type_="check",
    )
    op.create_check_constraint(
        "ck_source_sync_states_scope_kind",
        "knowledge_source_sync_states",
        "scope_kind IN ('GOOGLE_DRIVE_FOLDER','SMB_SHARE')",
    )
    op.drop_constraint(
        "ck_source_items_status",
        "knowledge_source_items",
        type_="check",
    )
    op.create_check_constraint(
        "ck_source_items_status",
        "knowledge_source_items",
        "status IN ('ACTIVE','RECONCILE_REQUIRED','DELETED')",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_source_items_status",
        "knowledge_source_items",
        type_="check",
    )
    op.create_check_constraint(
        "ck_source_items_status",
        "knowledge_source_items",
        "status IN ('ACTIVE','RECONCILE_REQUIRED')",
    )
    op.drop_constraint(
        "ck_source_sync_states_scope_kind",
        "knowledge_source_sync_states",
        type_="check",
    )
    op.create_check_constraint(
        "ck_source_sync_states_scope_kind",
        "knowledge_source_sync_states",
        "scope_kind = 'GOOGLE_DRIVE_FOLDER'",
    )
