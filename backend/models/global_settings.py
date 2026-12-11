from typing import Optional

from sqlalchemy import Boolean, Float, Integer, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class GlobalSettings(Base):
    __tablename__ = "global_settings"

    id                     : Mapped[int]           = mapped_column(Integer, primary_key=True)
    seerrcatalog_enabled          : Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    seerrcatalog_url              : Mapped[Optional[str]] = mapped_column(String(500))
    seerrcatalog_token            : Mapped[Optional[str]] = mapped_column(String(500))
    seerrcatalog_users            : Mapped[Optional[dict]] = mapped_column(JSONB)
    seerr_enabled          : Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    seerr_url              : Mapped[Optional[str]] = mapped_column(String(500))
    seerr_token            : Mapped[Optional[str]] = mapped_column(String(500))
    seerr_users            : Mapped[Optional[dict]] = mapped_column(JSONB)
    tmdb_api_key           : Mapped[Optional[str]] = mapped_column(String(255))
    mdblist_api_key        : Mapped[Optional[str]] = mapped_column(String(255))
    radarr_url             : Mapped[Optional[str]] = mapped_column(String(500))
    radarr_token           : Mapped[Optional[str]] = mapped_column(String(500))
    radarr_root_folder     : Mapped[Optional[str]] = mapped_column(String(500))
    radarr_quality_profile : Mapped[Optional[int]] = mapped_column(Integer)
    radarr_tags            : Mapped[Optional[list]] = mapped_column(JSONB)
    sonarr_url             : Mapped[Optional[str]] = mapped_column(String(500))
    sonarr_token           : Mapped[Optional[str]] = mapped_column(String(500))
    sonarr_root_folder     : Mapped[Optional[str]] = mapped_column(String(500))
    sonarr_quality_profile : Mapped[Optional[int]] = mapped_column(Integer)
    sonarr_tags            : Mapped[Optional[list]] = mapped_column(JSONB)
    sonarr_season_folder         : Mapped[bool]          = mapped_column(Boolean, nullable=False, server_default="true")
    radarr_require_approval      : Mapped[bool]          = mapped_column(Boolean, nullable=False, server_default="false")
    sonarr_require_approval      : Mapped[bool]          = mapped_column(Boolean, nullable=False, server_default="false")
    radarr_customize_on_add      : Mapped[bool]          = mapped_column(Boolean, nullable=False, server_default="false")
    sonarr_customize_on_add      : Mapped[bool]          = mapped_column(Boolean, nullable=False, server_default="false")
    tvdb_api_key                 : Mapped[Optional[str]] = mapped_column(String(255))
    tvdb_subscriber_pin          : Mapped[Optional[str]] = mapped_column(String(255))
    # Server-wide order key for users who haven't picked one themselves - same
    # override chain as the API keys above. NULL means aired order, the
    # historical behaviour.
    default_episode_order        : Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    image_cache_enabled          : Mapped[bool]          = mapped_column(Boolean, nullable=False, server_default="false")
    image_cache_limit_gb         : Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    enable_logged_out_navigation : Mapped[bool]          = mapped_column(Boolean, nullable=False, server_default="false")
    disable_comments             : Mapped[bool]          = mapped_column(Boolean, nullable=False, server_default="false")
    # Stable X-Plex-Client-Identifier for this Scrob instance. Generated on first
    # use of "Login with Plex"; kept forever so Plex keeps recognising the device.
    plex_client_identifier       : Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
