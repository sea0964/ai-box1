"""Merge existing NAS ACL and LINE V3 history. Plan-Item: DEMO-LINE."""

revision = "0025_merge_nas_line_v3"
down_revision = (
    "0024_nas_source_acl_policy",
    "0024_line_direct_link_v3_schema",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
