"""user_settings.auto_next_episode_on_watched and refresh_next_up_on_watched

Revision ID: autonextep
Revises: listautowatch
Create Date: 2026-12-17

Opt-in follow-ups to marking an episode watched: go to the next episode's
page, and re-render the Next Up section on Home.
"""
from alembic import op
import sqlalchemy as sa


revision = "autonextep"
down_revision = "listautowatch"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "user_settings",
        sa.Column("auto_next_episode_on_watched", sa.Boolean(), nullable=False, server_default="false"),
    )
    op.add_column(
        "user_settings",
        sa.Column("refresh_next_up_on_watched", sa.Boolean(), nullable=False, server_default="false"),
    )


def downgrade() -> None:
    op.drop_column("user_settings", "refresh_next_up_on_watched")
    op.drop_column("user_settings", "auto_next_episode_on_watched")
