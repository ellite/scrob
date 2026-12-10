"""Add per-user lists of titles hidden from Explore (#187).

Revision ID: explorehide
Revises: listautowatch
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "explorehide"
down_revision = "listautowatch"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user_settings", sa.Column("explore_hidden_movies", postgresql.JSONB(), server_default="[]"))
    op.add_column("user_settings", sa.Column("explore_hidden_shows", postgresql.JSONB(), server_default="[]"))


def downgrade() -> None:
    op.drop_column("user_settings", "explore_hidden_shows")
    op.drop_column("user_settings", "explore_hidden_movies")
