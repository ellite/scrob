"""Add optional scheduled Bingebase history pushes."""
from alembic import op
import sqlalchemy as sa

revision = "bingebase_push_schedule"
down_revision = "listautowatch"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("user_settings", sa.Column("bingebase_auto_push_interval", sa.Float(), nullable=True))


def downgrade():
    op.drop_column("user_settings", "bingebase_auto_push_interval")
