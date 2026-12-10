from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, Enum, Float, ForeignKey, Integer, String, Text, func, Index
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from core.sort_title import sort_title as make_sort_title

from .base import Base, MediaType


class Media(Base):
    __tablename__ = "media"
    __table_args__ = (
        Index("idx_media_tmdb_type", "tmdb_id", "media_type"),
        Index("idx_media_show_season_episode", "show_id", "season_number", "episode_number"),
        Index("idx_media_type_release_date", "media_type", "release_date"),
        Index("idx_media_type_tmdb_rating", "media_type", "tmdb_rating"),
        Index("idx_media_tvdb_type", "tvdb_id", "media_type"),
        Index("idx_media_imdb", "imdb_id"),
    )

    id             : Mapped[int]             = mapped_column(Integer, primary_key=True)
    # Provider identities. A row can carry any combination; tmdb_id is never a
    # TVDB id in disguise (that convention ended with migration tvdb1st). For
    # episodes, tvdb_id is the TVDB *episode* id, which is stable across
    # TheTVDB's alternate orderings - only (season, number) positions differ.
    tmdb_id        : Mapped[Optional[int]]   = mapped_column(Integer)
    tvdb_id        : Mapped[Optional[int]]   = mapped_column(Integer)
    imdb_id        : Mapped[Optional[str]]   = mapped_column(String(20))
    media_type     : Mapped[MediaType]       = mapped_column(Enum(MediaType), nullable=False)
    title          : Mapped[str]             = mapped_column(String(500), nullable=False)
    # A-Z key of title (no leading article, accents or punctuation), kept in
    # sync by the validator below; see core/sort_title.py.
    sort_title     : Mapped[Optional[str]]   = mapped_column(String(500), nullable=True)
    original_title : Mapped[Optional[str]]   = mapped_column(String(500))
    overview       : Mapped[Optional[str]]   = mapped_column(Text)
    poster_path    : Mapped[Optional[str]]   = mapped_column(String(500))
    backdrop_path  : Mapped[Optional[str]]   = mapped_column(String(500))
    release_date   : Mapped[Optional[str]]   = mapped_column(String(20))
    runtime        : Mapped[Optional[int]]   = mapped_column(Integer)
    tmdb_rating    : Mapped[Optional[float]] = mapped_column(Float)
    tagline        : Mapped[Optional[str]]   = mapped_column(Text)
    status         : Mapped[Optional[str]]   = mapped_column(String(100))
    tmdb_data      : Mapped[Optional[dict]]  = mapped_column(JSONB)
    adult          : Mapped[bool]            = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # Episodes only ↓
    show_id        : Mapped[Optional[int]]   = mapped_column(ForeignKey("shows.id", ondelete="SET NULL"))
    season_number  : Mapped[Optional[int]]   = mapped_column(Integer)
    episode_number : Mapped[Optional[int]]   = mapped_column(Integer)
    created_at     : Mapped[datetime]        = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at     : Mapped[datetime]        = mapped_column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)

    show         : Mapped[Optional["Show"]]   = relationship(back_populates="episodes")
    collections  : Mapped[list["Collection"]] = relationship(back_populates="media")
    watch_events : Mapped[list["WatchEvent"]] = relationship(back_populates="media")
    ratings      : Mapped[list["Rating"]]     = relationship(back_populates="media")
    list_items   : Mapped[list["ListItem"]]   = relationship(back_populates="media")

    @validates("title")
    def _set_sort_title(self, _key, value):
        self.sort_title = make_sort_title(value)
        return value
