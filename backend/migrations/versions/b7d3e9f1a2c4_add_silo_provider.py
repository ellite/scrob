"""add Silo provider

Revision ID: b7d3e9f1a2c4
Revises: origwatched01
Create Date: 2026-12-31
"""

from alembic import op
import sqlalchemy as sa


revision = "b7d3e9f1a2c4"
down_revision = "origwatched01"
branch_labels = None
depends_on = None

TYPES = ("plex", "jellyfin", "emby", "nuvio", "stremio", "arvio")


def _set_connection_types(types: tuple[str, ...]) -> None:
    op.drop_constraint("ck_msc_type", "media_server_connections", type_="check")
    op.create_check_constraint(
        "ck_msc_type",
        "media_server_connections",
        "type IN ({})".format(", ".join(f"'{t}'" for t in types)),
    )


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE collectionsource ADD VALUE IF NOT EXISTS 'silo'")
    _set_connection_types((*TYPES, "silo"))
    op.create_table(
        "silo_library_selections",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column(
            "connection_id",
            sa.Integer(),
            sa.ForeignKey("media_server_connections.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("library_id", sa.String(255), nullable=False),
        sa.Column("library_name", sa.String(500), nullable=False),
        sa.UniqueConstraint("connection_id", "library_id"),
    )


def downgrade() -> None:
    # Older releases cannot read rows with the 'silo' source (the enum value
    # itself cannot be dropped). Titles held only through Silo leave the
    # collection; watch history and ratings stay.
    op.execute(
        "DELETE FROM collections c WHERE EXISTS (SELECT 1 FROM collection_files f "
        "WHERE f.collection_id = c.id AND f.source = 'silo') AND NOT EXISTS (SELECT 1 FROM collection_files f "
        "WHERE f.collection_id = c.id AND f.source <> 'silo')"
    )
    op.execute("DELETE FROM collection_files WHERE source = 'silo'")
    op.execute("DELETE FROM sync_jobs WHERE source = 'silo'")
    op.drop_table("silo_library_selections")
    op.execute("DELETE FROM media_server_connections WHERE type = 'silo'")
    _set_connection_types(TYPES)
