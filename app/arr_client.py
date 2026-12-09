"""Thin wrapper around the Sonarr / Radarr v3 REST APIs.

Both apps share (almost) the same shape for quality definitions, and a close
enough shape for their library endpoints that we can normalize here.
"""
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Optional

import httpx

from app.models import Instance


class ArrError(RuntimeError):
    pass


class UnsupportedVersion(ArrError):
    pass


# Highest value (MB/min) each app's API accepts for a quality definition.
SIZE_LIMITS = {"sonarr": 1000.0, "radarr": 2000.0}


def is_supported(app_type: str, version: str) -> bool:
    """Sonarr v5 moved size limits into quality profiles, which Calibrarr can't
    write yet. An unreadable Sonarr version counts as unsupported."""
    if app_type != "sonarr":
        return True
    major = str(version).split(".")[0]
    return major.isdigit() and int(major) < 5


def _parse_media_runtime_minutes(runtime_str) -> Optional[float]:
    """Parses mediaInfo.runTime, e.g. "00:24:32" or "0:24:32.500" (Sonarr/Radarr
    format this as H:MM:SS, occasionally with fractional seconds). Returns None
    if missing or unparseable so callers can fall back to the nominal runtime.
    """
    if not runtime_str or not isinstance(runtime_str, str):
        return None
    parts = runtime_str.split(":")
    try:
        parts = [float(p) for p in parts]
    except ValueError:
        return None
    if len(parts) == 3:
        h, m, s = parts
    elif len(parts) == 2:
        h, m, s = 0.0, parts[0], parts[1]
    elif len(parts) == 1:
        h, m, s = 0.0, 0.0, parts[0]
    else:
        return None
    total_minutes = h * 60 + m + s / 60
    return total_minutes if total_minutes > 0 else None


@dataclass
class FileRecord:
    media_external_id: int
    file_title: str          # e.g. movie title, or "Episode 3" for a Sonarr episode file
    size_bytes: int
    runtime_minutes: float
    quality_id: int
    quality_name: str
    season_number: Optional[int] = None   # set for Sonarr files only
    episode_number: Optional[int] = None  # first episode number, for multi-episode files
    video_codec: Optional[str] = None     # e.g. "x264", "x265", "AV1" — from mediaInfo
    file_id: int = 0                      # Sonarr/Radarr file id
    episodes: list = field(default_factory=list)  # [[number, title], ...] for Sonarr

    @property
    def bitrate_mb_per_min(self) -> Optional[float]:
        if self.size_bytes <= 0 or not self.runtime_minutes or self.runtime_minutes <= 0:
            return None
        return (self.size_bytes / (1024 * 1024)) / self.runtime_minutes


def _client(instance: Instance) -> httpx.Client:
    return httpx.Client(
        base_url=instance.base_url.rstrip("/"),
        headers={"X-Api-Key": instance.api_key},
        timeout=30.0,
    )


def test_connection(instance: Instance) -> str:
    """Returns the app version string on success, raises ArrError otherwise."""
    path = "/api/v3/system/status"
    try:
        with _client(instance) as c:
            r = c.get(path)
            r.raise_for_status()
            data = r.json()
            return data.get("version", "unknown")
    except httpx.HTTPError as e:
        raise ArrError(f"Could not reach {instance.name}: {e}") from e


def ensure_supported(instance: Instance) -> None:
    """Re-reads the app version and records it on `instance` (caller commits).
    Raises UnsupportedVersion, so nothing is scanned or written."""
    version = test_connection(instance)
    instance.app_version = version
    instance.unsupported = not is_supported(instance.type, version)
    if instance.unsupported:
        raise UnsupportedVersion(f"Sonarr {version} is not supported yet (v5 support is planned)")


def get_quality_definitions(instance: Instance) -> list[dict]:
    with _client(instance) as c:
        r = c.get("/api/v3/qualitydefinition")
        r.raise_for_status()
        return r.json()


def update_quality_definition(instance: Instance, definition: dict) -> None:
    ensure_supported(instance)
    def_id = definition["id"]
    with _client(instance) as c:
        r = c.put(f"/api/v3/qualitydefinition/{def_id}", json=definition)
        r.raise_for_status()


def get_media_items(instance: Instance) -> list[dict]:
    """Normalized list of {external_id, title, year} for movies or shows."""
    path = "/api/v3/movie" if instance.type == "radarr" else "/api/v3/series"
    with _client(instance) as c:
        r = c.get(path)
        r.raise_for_status()
        items = r.json()
    return [{"external_id": i["id"], "title": i.get("title", "?"), "year": i.get("year")} for i in items]


def get_files(instance: Instance) -> list[FileRecord]:
    """All media files across the instance, with computed bitrate."""
    records: list[FileRecord] = []
    with _client(instance) as c:
        if instance.type == "radarr":
            r = c.get("/api/v3/movie")
            r.raise_for_status()
            for m in r.json():
                mf = m.get("movieFile")
                if not mf:
                    continue
                # Prefer the actual measured runtime of THIS file (mediaInfo,
                # from ffprobe/mediainfo at import time) over the movie's
                # nominal runtime — a director's cut, extended edition, or just
                # metadata drift can differ meaningfully from the file itself.
                actual_runtime = _parse_media_runtime_minutes((mf.get("mediaInfo") or {}).get("runTime"))
                runtime = actual_runtime or (m.get("runtime") or 0)
                q = mf.get("quality", {}).get("quality", {})
                codec = (mf.get("mediaInfo") or {}).get("videoCodec")
                records.append(FileRecord(
                    media_external_id=m["id"],
                    file_title=m.get("title", "?"),
                    size_bytes=mf.get("size", 0),
                    runtime_minutes=runtime,
                    quality_id=q.get("id", -1),
                    quality_name=q.get("name", "Unknown"),
                    video_codec=codec,
                    file_id=mf.get("id", 0),
                ))
        else:  # sonarr
            r = c.get("/api/v3/series")
            r.raise_for_status()
            series_list = r.json()
            # Sonarr's /api/v3/episodefile requires a seriesId filter — it 400s
            # if you call it with none, so we fetch per-series.
            for series in series_list:
                nominal_runtime = series.get("runtime") or 0
                fr = c.get("/api/v3/episodefile", params={"seriesId": series["id"]})
                fr.raise_for_status()
                ep_files = fr.json()
                if not ep_files:
                    continue

                # Episode files don't carry episode numbers themselves — look them
                # up via /episode and map back by episodeFileId (handles
                # multi-episode files too, e.g. a S01E03-E04 combined release).
                er = c.get("/api/v3/episode", params={"seriesId": series["id"]})
                er.raise_for_status()
                episodes_by_file: dict[int, list[dict]] = defaultdict(list)
                for ep in er.json():
                    efid = ep.get("episodeFileId")
                    if efid and ep.get("episodeNumber") is not None:
                        episodes_by_file[efid].append(ep)

                for ef in ep_files:
                    size = ef.get("size", 0)
                    file_episodes = sorted(episodes_by_file.get(ef["id"], []), key=lambda e: e["episodeNumber"])
                    # Prefer this specific file's measured runtime over the
                    # series' nominal per-episode runtime — a double-length
                    # premiere/finale (common in anime) would otherwise get its
                    # bitrate computed against a runtime half of its real one,
                    # making it look like a huge file when it's actually normal.
                    actual_runtime = _parse_media_runtime_minutes((ef.get("mediaInfo") or {}).get("runTime"))
                    # Without it, a multi-episode file needs every episode's
                    # runtime added up, not just one.
                    runtime = actual_runtime or sum(e.get("runtime") or nominal_runtime for e in file_episodes) \
                        or nominal_runtime
                    q = ef.get("quality", {}).get("quality", {})
                    codec = (ef.get("mediaInfo") or {}).get("videoCodec")
                    season_num = ef.get("seasonNumber")
                    ep_nums = [e["episodeNumber"] for e in file_episodes]
                    if not ep_nums:
                        episode_label = "Episode ?"
                    elif len(ep_nums) == 1:
                        episode_label = f"Episode {ep_nums[0]}"
                    else:
                        episode_label = f"Episodes {ep_nums[0]}-{ep_nums[-1]}"
                    records.append(FileRecord(
                        media_external_id=series["id"],
                        file_title=episode_label,
                        size_bytes=size,
                        runtime_minutes=runtime,
                        quality_id=q.get("id", -1),
                        quality_name=q.get("name", "Unknown"),
                        season_number=season_num,
                        episode_number=ep_nums[0] if ep_nums else None,
                        video_codec=codec,
                        file_id=ef["id"],
                        episodes=[[e["episodeNumber"], e.get("title") or f"Episode {e['episodeNumber']}"]
                                  for e in file_episodes],
                    ))
    return records
