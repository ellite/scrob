"""ignore_unmatched on media server and scrobble connections

Revision ID: ignoreunmatched
Revises: ratingsource
Create Date: 2026-12-04

When set, a connection drops items with no TMDB/TVDB match (home videos,
custom content) instead of storing them as unmatched stubs and listing them
as sync warnings (#551, #252).
"""
from alembic import op
import sqlalchemy as sa


revision = "ignoreunmatched"
down_revision = "ratingsource"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("media_server_connections", "scrobble_connections"):
        op.add_column(
            table,
            sa.Column("ignore_unmatched", sa.Boolean(), nullable=False, server_default="false"),
        )


def downgrade() -> None:
    for table in ("media_server_connections", "scrobble_connections"):
        op.drop_column(table, "ignore_unmatched")
