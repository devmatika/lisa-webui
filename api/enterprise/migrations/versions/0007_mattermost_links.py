"""Mattermost links: verified Mattermost user id -> Lisa user (one active link per id and per user).

Revision ID: 0007_mattermost_links
Revises: 0006_vault_write_back
"""
import sqlalchemy as sa
from alembic import op

revision = "0007_mattermost_links"
down_revision = "0006_vault_write_back"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "mattermost_links",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("mattermost_user_id", sa.String(64), nullable=False),
        sa.Column("user_id", sa.String(32), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("mattermost_name", sa.String(200), nullable=False),
        sa.Column("linked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_mattermost_links_mattermost_user_id", "mattermost_links", ["mattermost_user_id"])
    op.create_index("ix_mattermost_links_user_id", "mattermost_links", ["user_id"])
    op.create_index(
        "uq_mattermost_links_active_mm",
        "mattermost_links",
        ["mattermost_user_id"],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL"),
        sqlite_where=sa.text("revoked_at IS NULL"),
    )
    op.create_index(
        "uq_mattermost_links_active_user",
        "mattermost_links",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL"),
        sqlite_where=sa.text("revoked_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_table("mattermost_links")
