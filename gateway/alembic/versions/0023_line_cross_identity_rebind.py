"""Allow a revoked LINE subject to move between explicit AI Box users.

The session keeps the user that initiated the historical link operation.  It
must not prevent the stable provider-subject mapping from being reassigned
after an explicit revoke, so the session-to-identity foreign key only follows
the identity-link primary key.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0023_line_cross_identity_rebind"
down_revision: str | None = "0022_line_account_link_intents"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SESSIONS = "line_account_link_sessions"


def upgrade() -> None:
    op.drop_constraint(
        "fk_line_link_sessions_user_identity_link",
        SESSIONS,
        type_="foreignkey",
    )
    op.create_foreign_key(
        "fk_line_link_sessions_identity_link",
        SESSIONS,
        "identity_links",
        ["identity_link_id"],
        ["identity_link_id"],
        ondelete="CASCADE",
    )


def downgrade() -> None:
    op.execute(
        sa.text(
            """
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1
                    FROM line_account_link_sessions AS s
                    JOIN identity_links AS i
                      ON i.identity_link_id = s.identity_link_id
                    WHERE s.identity_link_id IS NOT NULL
                      AND s.user_id <> i.user_id
                ) THEN
                    RAISE EXCEPTION USING MESSAGE =
                        'cannot restore the composite LINE session identity FK '
                        'while cross-user rebind history exists';
                END IF;
            END
            $$
            """
        )
    )
    op.drop_constraint(
        "fk_line_link_sessions_identity_link",
        SESSIONS,
        type_="foreignkey",
    )
    op.create_foreign_key(
        "fk_line_link_sessions_user_identity_link",
        SESSIONS,
        "identity_links",
        ["user_id", "identity_link_id"],
        ["user_id", "identity_link_id"],
        ondelete="CASCADE",
    )
