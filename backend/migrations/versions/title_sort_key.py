"""Add sort_title (A-Z key without leading article) and backfill it.

Revision ID: titlesortkey
Revises: listautowatch
"""

from alembic import op
import sqlalchemy as sa

from core.sort_title import refill_sort_titles

revision = "titlesortkey"
down_revision = "listautowatch"
branch_labels = None
depends_on = None

_TABLES = ("media", "shows", "media_translations", "show_translations")


def upgrade() -> None:
    # Nullable without a default: a metadata-only change on PostgreSQL, and the
    # A-Z sorts fall back to lower(title) for any row the backfill missed.
    for table in _TABLES:
        op.add_column(table, sa.Column("sort_title", sa.String(500), nullable=True))
    # Id-ordered batches of 1000 rows per table (see core/sort_title.py).
    refill_sort_titles(op.get_bind())


def downgrade() -> None:
    for table in reversed(_TABLES):
        op.drop_column(table, "sort_title")
