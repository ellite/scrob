"""Store an optional per-connection app (anon) key for self-hosted Nuvio / ARVIO.

Revision ID: connappkey
Revises: listautowatch
"""

from alembic import op
import sqlalchemy as sa

revision = "connappkey"
down_revision = "listautowatch"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('media_server_connections', sa.Column('app_key', sa.String(length=1000), nullable=True))


def downgrade() -> None:
    op.drop_column('media_server_connections', 'app_key')
