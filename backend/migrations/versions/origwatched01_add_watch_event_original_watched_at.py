"""add original_watched_at to watch_events

Revision ID: origwatched01
Revises: listautowatch
"""

from alembic import op
import sqlalchemy as sa


revision = "origwatched01"
down_revision = "listautowatch"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The time a play had before the user first moved it to another date.
    # Syncs and imports that recognise known plays by their time count it as
    # known, so the source's copy at the old time is not added back.
    op.add_column('watch_events', sa.Column('original_watched_at', sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column('watch_events', 'original_watched_at')
