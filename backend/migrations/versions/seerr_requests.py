"""Seerr request provider and administrator-controlled user mapping."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
revision = "seerr_requests"
down_revision = "listautowatch"
branch_labels = None
depends_on = None

def upgrade():
    op.add_column("global_settings", sa.Column("seerr_enabled", sa.Boolean(), nullable=False, server_default="false"))
    op.add_column("global_settings", sa.Column("seerr_url", sa.String(500)))
    op.add_column("global_settings", sa.Column("seerr_token", sa.String(500)))
    op.add_column("global_settings", sa.Column("seerr_users", postgresql.JSONB()))

def downgrade():
    for name in ("seerr_users", "seerr_token", "seerr_url", "seerr_enabled"):
        op.drop_column("global_settings", name)
