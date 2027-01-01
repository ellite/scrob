"""user_settings.one_click_watched

Revision ID: oneclick
Revises: traktpkce
Create Date: 2026-12-04

Opt-in: the Watched button marks an unwatched movie or episode watched
"just now" in one click instead of opening the watch history popup (#568).
"""
from alembic import op
import sqlalchemy as sa


revision = "oneclick"
down_revision = "traktpkce"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "user_settings",
        sa.Column("one_click_watched", sa.Boolean(), nullable=False, server_default="false"),
    )


def downgrade() -> None:
    op.drop_column("user_settings", "one_click_watched")
