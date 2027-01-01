"""user_settings.spoiler_protection

Revision ID: spoilers
Revises: viewmodes
Create Date: 2026-12-04

Opt-in blurring of titles, descriptions, images, ratings, runtime and comments for
episodes and titles the user hasn't watched (#150).
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision = "spoilers"
down_revision = "viewmodes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user_settings", sa.Column("spoiler_protection", JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("user_settings", "spoiler_protection")
