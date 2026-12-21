"""SeerrCatalog request provider and administrator-controlled user mapping."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
revision = "seerrcatalog_requests"
down_revision = "seerr_requests"
branch_labels = None
depends_on = None

def upgrade():
    op.add_column("global_settings", sa.Column("seerrcatalog_enabled", sa.Boolean(), nullable=False, server_default="false"))
    op.add_column("global_settings", sa.Column("seerrcatalog_url", sa.String(500)))
    op.add_column("global_settings", sa.Column("seerrcatalog_token", sa.String(500)))
    op.add_column("global_settings", sa.Column("seerrcatalog_users", postgresql.JSONB()))

def downgrade():
    for name in ("seerrcatalog_users", "seerrcatalog_token", "seerrcatalog_url", "seerrcatalog_enabled"):
        op.drop_column("global_settings", name)
