"""trakt_code_verifier for Trakt PKCE device auth

Revision ID: traktpkce
Revises: ignoreunmatched
Create Date: 2026-12-04

New Trakt apps have no client secret (#457). The device flow then uses PKCE,
and the verifier has to survive between the start and poll requests.
"""
from alembic import op
import sqlalchemy as sa


revision = "traktpkce"
down_revision = "ignoreunmatched"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user_settings", sa.Column("trakt_code_verifier", sa.String(128), nullable=True))


def downgrade() -> None:
    op.drop_column("user_settings", "trakt_code_verifier")
