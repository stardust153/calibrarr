from datetime import datetime
from typing import Optional

from sqlmodel import SQLModel, Field


class Instance(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str
    type: str  # "sonarr" or "radarr"
    base_url: str
    api_key: str

    # --- everything below is per-instance, as requested ---
    auto_apply: bool = False                 # push calculated quality defs immediately vs. queue for review
    default_new_item_flag: str = "scan"      # "scan" or "ignore" — applied to newly-discovered movies/shows
    buffer_pct: float = 5.0                  # % over observed max / under observed min
    scan_interval_minutes: int = 1440        # periodic scan cadence
    min_sample_size: int = 3                 # minimum # of files in a quality tier before recalculating it
    # Changes no bigger than this are ignored entirely.
    min_diff_value: float = 0.5
    min_diff_unit: str = "mbmin"             # "mbmin" or "pct"
    # With auto_apply on, changes bigger than this wait for review instead.
    review_threshold_value: float = 10.0
    review_threshold_unit: str = "pct"       # "mbmin" or "pct"
    # Last version reported by the app; `unsupported` blocks scans and writes.
    app_version: Optional[str] = None
    unsupported: bool = False

    last_scan_at: Optional[datetime] = None
    last_scan_status: Optional[str] = None
    created_at: datetime = Field(default_factory=datetime.utcnow)


class MediaItem(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    instance_id: int = Field(foreign_key="instance.id", index=True)
    external_id: int          # movie id (Radarr) or series id (Sonarr)
    title: str
    year: Optional[int] = None
    flag: str = "scan"        # "scan" or "ignore"
    is_override: bool = False # True once a user has manually touched this item's flag
    file_count: int = 0
    updated_at: datetime = Field(default_factory=datetime.utcnow)


class SeasonFlag(SQLModel, table=True):
    """Explicit scan/ignore override for one season of a show. Absence of a row
    means the season inherits the show's (MediaItem) flag."""
    id: Optional[int] = Field(default=None, primary_key=True)
    instance_id: int = Field(foreign_key="instance.id", index=True)
    series_external_id: int = Field(index=True)
    season_number: int
    flag: str  # "scan" or "ignore"


class EpisodeFlag(SQLModel, table=True):
    """Explicit scan/ignore override for one episode. Absence of a row means the
    episode inherits its season's (then show's) flag."""
    id: Optional[int] = Field(default=None, primary_key=True)
    instance_id: int = Field(foreign_key="instance.id", index=True)
    series_external_id: int = Field(index=True)
    season_number: int
    episode_number: int
    flag: str  # "scan" or "ignore"


class TierCalculation(SQLModel, table=True):
    """Snapshot of the most recent calculation for one quality tier, persisted on
    every scan regardless of whether it produced a queued change. This is what
    makes it possible to see what a tier actually computed to even when it
    matched what's already live (and so never showed up in the queue)."""
    id: Optional[int] = Field(default=None, primary_key=True)
    instance_id: int = Field(foreign_key="instance.id", index=True)
    quality_id: int
    quality_name: str
    calculated_min: float
    calculated_max: float
    calculated_preferred: Optional[float] = None
    sample_count: int
    leniency: float
    chauvenet_z: float = 1.0  # unused since switching to the grow-the-core outlier method; kept for
                              # backward compatibility with existing rows, not written to going forward
    core_size: Optional[int] = None  # how many of the tier's files ended up in the "normal" core
    computed_at: datetime = Field(default_factory=datetime.utcnow)


class QualityTierOverride(SQLModel, table=True):
    """Optional per-quality-tier buffer override, layered on top of the instance default."""
    id: Optional[int] = Field(default=None, primary_key=True)
    instance_id: int = Field(foreign_key="instance.id", index=True)
    quality_id: int
    buffer_pct: float


class ChangeQueueItem(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    instance_id: int = Field(foreign_key="instance.id", index=True)
    quality_id: int
    quality_name: str
    old_min: float
    old_max: float
    old_preferred: Optional[float] = None
    new_min: float
    new_max: float
    new_preferred: Optional[float] = None
    sample_count: int
    status: str = "pending"  # pending, applied, rejected, auto_applied
    created_at: datetime = Field(default_factory=datetime.utcnow)
    resolved_at: Optional[datetime] = None
    # statuses also include "reverted"
    old_raw: Optional[str] = None   # JSON of the live values before the change (keeps null = unlimited)
    note: Optional[str] = None      # why it was queued, or why applying failed
    hidden: bool = False            # removed from the queue page, still kept as history


class OutlierFlag(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    instance_id: int = Field(foreign_key="instance.id", index=True)
    media_item_id: int = Field(foreign_key="mediaitem.id", index=True)
    media_title: str
    file_title: str
    quality_id: int
    quality_name: str
    bitrate_mb_min: float
    tier_median: float
    tier_low_bound: float
    tier_high_bound: float
    tier_inlier_min: Optional[float] = None  # smallest non-outlier value feeding the buffered min
    tier_inlier_max: Optional[float] = None  # largest non-outlier value feeding the buffered max
    season_number: Optional[int] = None      # set for Sonarr episode files, so "dismiss" can
    episode_number: Optional[int] = None     # target the specific episode instead of the whole show
    video_codec: Optional[str] = None        # e.g. "x264", "x265", "AV1" — helps explain why a file is big/small
    detected_at: datetime = Field(default_factory=datetime.utcnow)
    dismissed: bool = False
    file_id: Optional[int] = None            # Sonarr/Radarr file id; a replaced file gets a new one


class TierCeiling(SQLModel, table=True):
    """Optional hard maximum (MB/min) for one quality tier."""
    id: Optional[int] = Field(default=None, primary_key=True)
    instance_id: int = Field(foreign_key="instance.id", index=True)
    quality_id: int
    max_size: float


class CachedFile(SQLModel, table=True):
    """The file list from the last full scan, so one tier can be recalculated
    (and the Sonarr show tree drawn) without re-reading the whole library."""
    id: Optional[int] = Field(default=None, primary_key=True)
    instance_id: int = Field(foreign_key="instance.id", index=True)
    media_external_id: int
    file_id: int
    file_title: str
    size_bytes: int
    runtime_minutes: float
    quality_id: int = Field(index=True)
    quality_name: str
    season_number: Optional[int] = None
    episode_number: Optional[int] = None
    video_codec: Optional[str] = None
    episodes_json: str = "[]"  # [[episode_number, title], ...]
