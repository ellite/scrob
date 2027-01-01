"""user_settings.home_sections

Revision ID: homesections
Revises: oneclick
Create Date: 2026-12-04

Per-user homepage section order and visibility (#114). Null keeps the
default layout.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision = "homesections"
down_revision = "oneclick"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user_settings", sa.Column("home_sections", JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("user_settings", "home_sections")
