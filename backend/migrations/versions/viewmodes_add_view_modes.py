"""user_settings.view_modes

Revision ID: viewmodes
Revises: homesections
Create Date: 2026-12-04

Grid or list layout per page (Next Up, Movies, Shows), #499 and #120.
Null keeps the grid everywhere.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision = "viewmodes"
down_revision = "homesections"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user_settings", sa.Column("view_modes", JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("user_settings", "view_modes")
