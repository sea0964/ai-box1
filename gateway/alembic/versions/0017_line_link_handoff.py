"""Add replay metadata for the LINE account-link handoff.

Revision ID: 0017_line_link_handoff
Revises: 0016_line_linking_foundation
Create Date: 2026-08-31

The rollout and rollback are maintenance operations: every Gateway and issuer
must be stopped before either direction.  A destructive downgrade additionally
requires the external non-rollback recovery fence to be raised to at least
downgrade-start server time plus 305 seconds before this migration is invoked.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0017_line_link_handoff"
down_revision: str | None = "0016_line_linking_foundation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "line_account_link_sessions"


def _expire_pending(predicate: str) -> None:
    op.execute(
        sa.text(
            f"""
            UPDATE {TABLE}
            SET status = 'EXPIRED',
                completed_at = GREATEST(created_at, transaction_timestamp()),
                updated_at = GREATEST(updated_at, transaction_timestamp())
            WHERE {predicate}
            """
        )
    )


def upgrade() -> None:
    op.add_column(
        TABLE,
        sa.Column("handoff_digest", sa.String(length=64), nullable=True),
    )
    op.add_column(
        TABLE,
        sa.Column(
            "redirect_committed_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )

    # With every old Gateway stopped, retire every legacy live session before
    # installing the constraint that permanently rejects null-handoff PENDING.
    _expire_pending("status = 'PENDING' AND handoff_digest IS NULL")

    op.create_check_constraint(
        "ck_line_link_sessions_handoff_digest",
        TABLE,
        "handoff_digest IS NULL OR handoff_digest ~ '^[0-9a-f]{64}$'",
    )
    op.create_check_constraint(
        "ck_line_link_sessions_pending_handoff",
        TABLE,
        "status <> 'PENDING' OR handoff_digest IS NOT NULL",
    )
    op.create_check_constraint(
        "ck_line_link_sessions_redirect_requires_handoff",
        TABLE,
        "redirect_committed_at IS NULL OR handoff_digest IS NOT NULL",
    )
    op.create_check_constraint(
        "ck_line_link_sessions_redirect_window",
        TABLE,
        "redirect_committed_at IS NULL OR "
        "(redirect_committed_at >= created_at "
        "AND redirect_committed_at <= expires_at)",
    )
    op.create_check_constraint(
        "ck_line_link_sessions_handoff_terminal_authorized",
        TABLE,
        "handoff_digest IS NULL "
        "OR status IN ('PENDING', 'EXPIRED') "
        "OR redirect_committed_at IS NOT NULL",
    )
    op.create_check_constraint(
        "ck_line_link_sessions_handoff_terminal_commit",
        TABLE,
        "handoff_digest IS NULL "
        "OR status NOT IN ('CONSUMED', 'FAILED') "
        "OR (redirect_committed_at IS NOT NULL "
        "AND completed_at IS NOT NULL "
        "AND redirect_committed_at <= completed_at)",
    )
    op.create_index(
        "uq_line_link_sessions_handoff_digest",
        TABLE,
        ["handoff_digest"],
        unique=True,
        postgresql_where=sa.text("handoff_digest IS NOT NULL"),
    )


def downgrade() -> None:
    # The external 305-second fence is mandatory before this destructive step.
    # Expiring accepted-but-not-completed rows prevents an old binary from
    # treating them as live after the replay columns have been removed.
    _expire_pending("status = 'PENDING' AND handoff_digest IS NOT NULL")

    op.drop_index(
        "uq_line_link_sessions_handoff_digest",
        table_name=TABLE,
    )
    for constraint_name in (
        "ck_line_link_sessions_handoff_terminal_commit",
        "ck_line_link_sessions_handoff_terminal_authorized",
        "ck_line_link_sessions_redirect_window",
        "ck_line_link_sessions_redirect_requires_handoff",
        "ck_line_link_sessions_pending_handoff",
        "ck_line_link_sessions_handoff_digest",
    ):
        op.drop_constraint(
            constraint_name,
            TABLE,
            type_="check",
        )
    op.drop_column(TABLE, "redirect_committed_at")
    op.drop_column(TABLE, "handoff_digest")
