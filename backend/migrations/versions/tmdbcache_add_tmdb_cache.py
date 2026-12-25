"""add tmdb_cache (persisted TMDB responses)

Revision ID: tmdbcache
Revises: listautowatch
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision = "tmdbcache"
down_revision = "listautowatch"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "tmdb_cache",
        sa.Column("key", sa.Text(), primary_key=True),
        sa.Column("value", JSONB(), nullable=False),
        sa.Column("fetched_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_tmdb_cache_fetched_at", "tmdb_cache", ["fetched_at"])


def downgrade() -> None:
    op.drop_table("tmdb_cache")
