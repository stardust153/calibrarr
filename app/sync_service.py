import json
import threading
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime

from sqlmodel import Session, select

from app import arr_client, calculator
from app.models import (
    Instance,
    MediaItem,
    QualityTierOverride,
    ChangeQueueItem,
    OutlierFlag,
    SeasonFlag,
    EpisodeFlag,
    TierCalculation,
    TierCeiling,
    CachedFile,
)

SIZE_KEYS = ("minSize", "maxSize", "preferredSize")
APPLIED = ("applied", "auto_applied")


class Busy(RuntimeError):
    """Another scan or write is already running for this instance."""


# One lock per instance. Calibrarr runs as a single process, so this is enough
# to stop scans, recalculations and writes from interleaving.
_locks: dict[int, threading.Lock] = defaultdict(threading.Lock)
_scanning: set[int] = set()


def is_scanning(instance_id: int) -> bool:
    return instance_id in _scanning


def mark_scanning(instance_id: int) -> None:
    _scanning.add(instance_id)


@contextmanager
def instance_lock(instance_id: int, timeout: float = 5.0):
    lock = _locks[instance_id]
    if not lock.acquire(timeout=timeout):
        raise Busy("A scan or update is running for this instance. Try again when it finishes.")
    try:
        yield
    finally:
        lock.release()


def exceeds(key: str, old, new, value: float, unit: str) -> bool:
    """Is the change from `old` to `new` bigger than the threshold? A missing
    max/preferred means "unlimited", so replacing it always counts. A percentage
    of zero can't be computed, so any change from zero counts too."""
    if new is None:
        return False
    if old is None and key != "minSize":
        return True
    old = old or 0.0
    delta = abs(new - old)
    if delta < 1e-9:
        return False
    if unit == "pct":
        return old == 0 or delta / old * 100 > value
    return delta > value


def _rows(session: Session, model, instance_id: int, *where):
    return session.exec(select(model).where(model.instance_id == instance_id, *where)).all()


def _buffer_for_tier(session: Session, instance: Instance, quality_id: int) -> float:
    override = _rows(session, QualityTierOverride, instance.id, QualityTierOverride.quality_id == quality_id)
    return override[0].buffer_pct if override else instance.buffer_pct


def _sync_media_items(session: Session, instance: Instance) -> dict[int, MediaItem]:
    """Upsert MediaItem rows; new items get the instance's default flag. Returns a
    lookup by external_id."""
    remote_items = arr_client.get_media_items(instance)
    existing = {mi.external_id: mi for mi in _rows(session, MediaItem, instance.id)}
    result: dict[int, MediaItem] = {}
    for ri in remote_items:
        mi = existing.get(ri["external_id"])
        if mi is None:
            mi = MediaItem(
                instance_id=instance.id,
                external_id=ri["external_id"],
                title=ri["title"],
                year=ri["year"],
                flag=instance.default_new_item_flag,
                is_override=False,
            )
        else:
            mi.title = ri["title"]
            mi.year = ri["year"]
        session.add(mi)
        result[ri["external_id"]] = mi
    session.commit()
    return result


def _effective_flag(mi: MediaItem, f, season_flags: dict, episode_flags: dict) -> str:
    """Resolves episode -> season -> show inheritance for Sonarr files. Radarr
    files (no season_number) just use the show/movie's own flag."""
    if f.season_number is None:
        return mi.flag
    return (
        episode_flags.get((mi.external_id, f.season_number, f.episode_number))
        or season_flags.get((mi.external_id, f.season_number))
        or mi.flag
    )


def _store_cache(session: Session, instance: Instance, files: list) -> None:
    for row in _rows(session, CachedFile, instance.id):
        session.delete(row)
    for f in files:
        session.add(CachedFile(
            instance_id=instance.id, media_external_id=f.media_external_id, file_id=f.file_id,
            file_title=f.file_title, size_bytes=f.size_bytes, runtime_minutes=f.runtime_minutes,
            quality_id=f.quality_id, quality_name=f.quality_name, season_number=f.season_number,
            episode_number=f.episode_number, video_codec=f.video_codec, episodes_json=json.dumps(f.episodes),
        ))
    session.commit()


def _cached_files(session: Session, instance: Instance) -> list:
    return [
        arr_client.FileRecord(
            media_external_id=c.media_external_id, file_title=c.file_title, size_bytes=c.size_bytes,
            runtime_minutes=c.runtime_minutes, quality_id=c.quality_id, quality_name=c.quality_name,
            season_number=c.season_number, episode_number=c.episode_number, video_codec=c.video_codec,
            file_id=c.file_id, episodes=json.loads(c.episodes_json),
        )
        for c in _rows(session, CachedFile, instance.id)
    ]


def run_scan(session: Session, instance: Instance) -> str:
    """Runs one full sync + recalculation pass for an instance. Returns a short status string."""
    instance_id = instance.id
    lock = _locks[instance_id]
    if not lock.acquire(blocking=False):
        return "already running"
    _scanning.add(instance_id)
    try:
        try:
            arr_client.ensure_supported(instance)
            items = _sync_media_items(session, instance)
            files = arr_client.get_files(instance)
            definitions = arr_client.get_quality_definitions(instance)
            _store_cache(session, instance, files)
            applied, queued = _recalculate(session, instance, items, files, definitions)
            status = "ok"
            if applied or queued:
                status = f"ok — {applied} tier(s) auto-applied, {queued} waiting for review"
        except arr_client.UnsupportedVersion as e:
            status = f"skipped: {e}"
        except Exception as e:  # noqa: BLE001
            session.rollback()
            status = f"error: {e}"
        instance.last_scan_status = status
        instance.last_scan_at = datetime.utcnow()
        session.add(instance)
        session.commit()
        return status
    finally:
        _scanning.discard(instance_id)
        lock.release()


def _recalculate_tier_locked(session: Session, instance: Instance, quality_id: int) -> str:
    """Recalculates one tier from the cached file list. Returns "" or a message."""
    files = _cached_files(session, instance)
    if not files:
        return "Saved. The tier will be recalculated on the next scan."
    try:
        arr_client.ensure_supported(instance)
        definitions = arr_client.get_quality_definitions(instance)
        items = {mi.external_id: mi for mi in _rows(session, MediaItem, instance.id)}
        _recalculate(session, instance, items, files, definitions, only={quality_id})
    except Exception as e:  # noqa: BLE001
        session.rollback()
        return f"Saved, but the tier could not be recalculated: {e}"
    return ""


def _recalculate(session, instance, items_by_ext_id, files, definitions, only=None) -> tuple[int, int]:
    """Recalculates every tier (or just those in `only`). Returns (applied, queued)."""
    season_flags = {
        (sf.series_external_id, sf.season_number): sf.flag for sf in _rows(session, SeasonFlag, instance.id)
    }
    episode_flags = {
        (ef.series_external_id, ef.season_number, ef.episode_number): ef.flag
        for ef in _rows(session, EpisodeFlag, instance.id)
    }

    # Drop old flags before recomputing; dismissed ones are kept.
    dismissed: set[tuple[int, int]] = set()
    legacy: dict[tuple, OutlierFlag] = {}
    for o in _rows(session, OutlierFlag, instance.id):
        if only is not None and o.quality_id not in only:
            continue
        if not o.dismissed:
            session.delete(o)
        elif o.file_id is None:
            legacy[(o.media_item_id, o.quality_id, o.season_number, o.episode_number)] = o
        else:
            dismissed.add((o.file_id, o.quality_id))

    by_quality: dict[int, list] = defaultdict(list)
    counts: dict[int, int] = defaultdict(int)
    for f in files:
        mi = items_by_ext_id.get(f.media_external_id)
        if mi is None:
            continue
        counts[f.media_external_id] += 1
        # Dismissals made by older versions weren't tied to a file: tie each to
        # whatever file currently sits in that slot.
        old = legacy.pop((mi.id, f.quality_id, f.season_number, f.episode_number), None)
        if old is not None:
            old.file_id = f.file_id
            session.add(old)
            dismissed.add((f.file_id, f.quality_id))
        if only is not None and f.quality_id not in only:
            continue
        if _effective_flag(mi, f, season_flags, episode_flags) != "scan":
            continue
        br = f.bitrate_mb_per_min
        if br is not None:
            by_quality[f.quality_id].append((br, f))
    if only is None:
        for ext_id, mi in items_by_ext_id.items():
            mi.file_count = counts[ext_id]
            session.add(mi)
    session.commit()

    definitions_by_qid = {d["quality"]["id"]: d for d in definitions}
    pending_tiers = {
        q.quality_id for q in _rows(session, ChangeQueueItem, instance.id, ChangeQueueItem.status == "pending")
        if only is None or q.quality_id in only
    }
    applied = queued = 0
    for quality_id in sorted(set(by_quality) | pending_tiers):
        pairs = by_quality.get(quality_id, [])
        if quality_id not in definitions_by_qid or len(pairs) < instance.min_sample_size:
            _drop_pending(session, instance, quality_id)
            continue
        outcome = _recalculate_one(
            session, instance, quality_id, pairs, definitions_by_qid[quality_id], items_by_ext_id, dismissed,
        )
        applied += outcome == "applied"
        queued += outcome == "queued"
    return applied, queued


def _drop_pending(session, instance, quality_id) -> None:
    for q in _rows(session, ChangeQueueItem, instance.id,
                   ChangeQueueItem.quality_id == quality_id, ChangeQueueItem.status == "pending"):
        session.delete(q)
    session.commit()


def _recalculate_one(session, instance, quality_id, pairs, definition, items_by_ext_id, dismissed) -> str:
    def is_dismissed(f):
        return (f.file_id, quality_id) in dismissed

    values = [v for v, _ in pairs]
    # Leniency widens the min/max padding for small samples. It does not change
    # which files are flagged as outliers.
    leniency = calculator.small_sample_leniency(len(values), instance.min_sample_size)
    stats = calculator.compute_tier_stats(values, stdev_multiplier=leniency)
    included = calculator.resolve_inlier_values(pairs, stats, is_dismissed)
    adj_min, adj_max = min(included), max(included)

    buffer_pct = _buffer_for_tier(session, instance, quality_id)
    new_min, new_max = calculator.anchored_min_max(adj_min, adj_max, stats.anchor_margin, buffer_pct)
    ceiling = _rows(session, TierCeiling, instance.id, TierCeiling.quality_id == quality_id)
    limit = arr_client.SIZE_LIMITS[instance.type]
    if ceiling:
        limit = min(limit, ceiling[0].max_size)
    new_max = min(new_max, limit)
    new_min = min(new_min, new_max)

    # A dismissal that stretches one side of the range also clears every other
    # file on that side which now fits inside the calculated limit.
    dismissed_values = [v for v, f in pairs if is_dismissed(f)]
    covers_high = any(v > stats.high_bound for v in dismissed_values)
    covers_low = any(v < stats.low_bound for v in dismissed_values)
    for value, f in pairs:
        high = value > stats.high_bound and not (covers_high and value <= new_max)
        low = value < stats.low_bound and not (covers_low and value >= new_min)
        if not (high or low) or is_dismissed(f):
            continue
        mi = items_by_ext_id[f.media_external_id]
        title = f"{mi.title} (S{f.season_number:02d})" if f.season_number is not None else mi.title
        session.add(OutlierFlag(
            instance_id=instance.id, media_item_id=mi.id, media_title=title, file_title=f.file_title,
            quality_id=quality_id, quality_name=f.quality_name, bitrate_mb_min=round(value, 1),
            tier_median=round(stats.median, 1), tier_low_bound=round(stats.low_bound, 1),
            tier_high_bound=round(stats.high_bound, 1), tier_inlier_min=round(adj_min, 1),
            tier_inlier_max=round(adj_max, 1), season_number=f.season_number,
            episode_number=f.episode_number, video_codec=f.video_codec, file_id=f.file_id,
        ))

    live = {k: definition.get(k) for k in SIZE_KEYS}
    has_preferred = live["preferredSize"] is not None
    new = {
        "minSize": new_min,
        "maxSize": new_max,
        # Preferred stays on the plain fence-based mean, kept inside min/max.
        "preferredSize": round(min(max(stats.inlier_mean, new_min), new_max), 1) if has_preferred else None,
    }
    name = definition.get("title", str(quality_id))

    calc = _rows(session, TierCalculation, instance.id, TierCalculation.quality_id == quality_id)
    calc = calc[0] if calc else TierCalculation(
        instance_id=instance.id, quality_id=quality_id, quality_name=name, calculated_min=0,
        calculated_max=0, sample_count=0, leniency=1,
    )
    calc.quality_name = name
    calc.calculated_min, calc.calculated_max = new_min, new_max
    calc.calculated_preferred = new["preferredSize"]
    calc.sample_count, calc.leniency, calc.core_size = stats.count, round(leniency, 2), stats.core_size
    calc.computed_at = datetime.utcnow()
    session.add(calc)
    session.commit()

    def any_exceeds(reference, value, unit):
        return any(exceeds(k, reference[k], new[k], value, unit) for k in SIZE_KEYS)

    if not any_exceeds(live, instance.min_diff_value, instance.min_diff_unit):
        _drop_pending(session, instance, quality_id)
        return "unchanged"

    # A rejected (or reverted) proposal stays rejected until the new one differs
    # from it by more than the minimum difference.
    history = _rows(session, ChangeQueueItem, instance.id,
                    ChangeQueueItem.quality_id == quality_id, ChangeQueueItem.status != "pending")
    last = max(history, key=lambda q: (q.resolved_at or q.created_at, q.id), default=None)
    if last and last.status in ("rejected", "reverted"):
        refused = {"minSize": last.new_min, "maxSize": last.new_max, "preferredSize": last.new_preferred}
        if refused["preferredSize"] is None:
            refused["preferredSize"] = new["preferredSize"]
        if not any_exceeds(refused, instance.min_diff_value, instance.min_diff_unit):
            _drop_pending(session, instance, quality_id)
            return "unchanged"

    pending = _rows(session, ChangeQueueItem, instance.id,
                    ChangeQueueItem.quality_id == quality_id, ChangeQueueItem.status == "pending")
    item = pending[0] if pending else ChangeQueueItem(
        instance_id=instance.id, quality_id=quality_id, quality_name=name, old_min=0, old_max=0,
        new_min=0, new_max=0, sample_count=0,
    )
    item.quality_name = name
    _set_old(item, live)
    item.new_min, item.new_max, item.new_preferred = new_min, new_max, new["preferredSize"]
    item.sample_count = stats.count
    item.created_at = datetime.utcnow()
    item.hidden = False
    item.note = None

    outcome = "queued"
    if instance.auto_apply:
        if any_exceeds(live, instance.review_threshold_value, instance.review_threshold_unit):
            item.note = "Larger than the review threshold"
        else:
            try:
                _write(instance, definition, new)
                item.status = "auto_applied"
                item.resolved_at = datetime.utcnow()
                outcome = "applied"
            except Exception as e:  # noqa: BLE001
                item.note = f"Auto-apply failed: {e}"
    session.add(item)
    session.commit()
    return outcome


def _set_old(item: ChangeQueueItem, live: dict) -> None:
    item.old_raw = json.dumps(live)
    item.old_min = live["minSize"] or 0
    item.old_max = live["maxSize"] or 0
    item.old_preferred = live["preferredSize"]


def _old_values(item: ChangeQueueItem) -> dict:
    if item.old_raw:
        return json.loads(item.old_raw)
    # Rows from older versions stored "unlimited" max as 0.
    return {"minSize": item.old_min, "maxSize": item.old_max or None, "preferredSize": item.old_preferred}


def _write(instance: Instance, definition: dict, values: dict) -> None:
    updated = dict(definition)
    updated["minSize"] = values["minSize"]
    updated["maxSize"] = values["maxSize"]
    if "preferredSize" in updated:
        updated["preferredSize"] = values["preferredSize"]
    limit = arr_client.SIZE_LIMITS[instance.type]
    for key in SIZE_KEYS:
        if updated.get(key) is not None and not 0 <= updated[key] <= limit:
            raise arr_client.ArrError(f"{key} {updated[key]} is outside 0–{limit:g} MB/min")
    arr_client.update_quality_definition(instance, updated)


def _same(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return abs(a - b) < 0.05


def _definition_for(instance: Instance, quality_id: int) -> dict:
    for d in arr_client.get_quality_definitions(instance):
        if d["quality"]["id"] == quality_id:
            return d
    raise arr_client.ArrError("That quality tier no longer exists")


def approve_change(session: Session, queue_id: int) -> str:
    item = session.get(ChangeQueueItem, queue_id)
    if not item:
        return "That change no longer exists."
    with instance_lock(item.instance_id):
        session.refresh(item)
        if item.status != "pending":
            return f"That change is already {item.status}."
        instance = session.get(Instance, item.instance_id)
        try:
            arr_client.ensure_supported(instance)
            definition = _definition_for(instance, item.quality_id)
            live = {k: definition.get(k) for k in SIZE_KEYS}
            old = _old_values(item)
            if not all(_same(live[k], old[k]) for k in SIZE_KEYS):
                _set_old(item, live)
                item.note = "Live values changed since this was proposed"
                session.add(item)
                session.commit()
                return "Not applied: the live values changed. The row now shows them; check it and approve again."
            preferred = item.new_preferred if item.new_preferred is not None else live["preferredSize"]
            _write(instance, definition, {
                "minSize": item.new_min, "maxSize": item.new_max, "preferredSize": preferred,
            })
        except Exception as e:  # noqa: BLE001
            session.add(instance)
            session.commit()
            return f"Not applied: {e}"
        item.status = "applied"
        item.note = None
        item.resolved_at = datetime.utcnow()
        session.add(item)
        session.commit()
    return ""


def reject_change(session: Session, queue_id: int) -> str:
    item = session.get(ChangeQueueItem, queue_id)
    if not item:
        return "That change no longer exists."
    with instance_lock(item.instance_id):
        session.refresh(item)
        if item.status != "pending":
            return f"That change is already {item.status}."
        item.status = "rejected"
        item.resolved_at = datetime.utcnow()
        session.add(item)
        session.commit()
    return ""


def revert_change(session: Session, queue_id: int) -> str:
    """Puts back the values from before an applied change. Only allowed while the
    live values are still the ones that change wrote."""
    item = session.get(ChangeQueueItem, queue_id)
    if not item:
        return "That change no longer exists."
    with instance_lock(item.instance_id):
        session.refresh(item)
        if item.status not in APPLIED:
            return "Only an applied change can be reverted."
        instance = session.get(Instance, item.instance_id)
        try:
            arr_client.ensure_supported(instance)
            definition = _definition_for(instance, item.quality_id)
            written = {"minSize": item.new_min, "maxSize": item.new_max, "preferredSize": item.new_preferred}
            if not all(written[k] is None or _same(definition.get(k), written[k]) for k in SIZE_KEYS):
                return "Not reverted: the live values have changed since. Revert newer changes first."
            _write(instance, definition, _old_values(item))
        except Exception as e:  # noqa: BLE001
            session.add(instance)
            session.commit()
            return f"Not reverted: {e}"
        item.status = "reverted"
        item.resolved_at = datetime.utcnow()
        item.hidden = False
        session.add(item)
        _drop_pending(session, instance, item.quality_id)
    return ""


def clear_queue(session: Session, instance_id: int) -> None:
    """Removes pending rows and hides the rest, so history and revert survive."""
    with instance_lock(instance_id):
        for q in _rows(session, ChangeQueueItem, instance_id):
            if q.status == "pending":
                session.delete(q)
            else:
                q.hidden = True
                session.add(q)
        session.commit()


def dismiss_outlier(session: Session, outlier_id: int) -> str:
    outlier = session.get(OutlierFlag, outlier_id)
    if not outlier:
        return "That outlier no longer exists."
    instance_id, quality_id = outlier.instance_id, outlier.quality_id
    with instance_lock(instance_id):
        outlier = session.get(OutlierFlag, outlier_id, populate_existing=True)
        if not outlier:
            return "That outlier no longer exists."
        outlier.dismissed = True
        session.add(outlier)
        session.commit()
        return _recalculate_tier_locked(session, session.get(Instance, instance_id), quality_id)


def undismiss_outliers(session: Session, instance_id: int, outlier_ids: list[int]) -> str:
    with instance_lock(instance_id):
        tiers = set()
        for oid in outlier_ids:
            o = session.get(OutlierFlag, oid)
            if o and o.instance_id == instance_id and o.dismissed:
                tiers.add(o.quality_id)
                session.delete(o)
        session.commit()
        instance = session.get(Instance, instance_id)
        messages = [_recalculate_tier_locked(session, instance, q) for q in sorted(tiers)]
    return next((m for m in messages if m), "")


def ignore_outlier(session: Session, outlier_id: int) -> str:
    """Excludes the movie/episode behind an outlier, then recalculates its tier."""
    o = session.get(OutlierFlag, outlier_id)
    if not o:
        return "That outlier no longer exists."
    instance_id, quality_id = o.instance_id, o.quality_id
    with instance_lock(instance_id):
        o = session.get(OutlierFlag, outlier_id, populate_existing=True)
        if not o:
            return "That outlier no longer exists."
        mi = session.get(MediaItem, o.media_item_id)
        if mi and o.season_number is not None:
            if o.episode_number is None:
                return "Sonarr didn't report an episode number; set the flag on the Shows page."
            lookup = dict(instance_id=instance_id, series_external_id=mi.external_id,
                          season_number=o.season_number, episode_number=o.episode_number)
            row = session.exec(select(EpisodeFlag).filter_by(**lookup)).first() or EpisodeFlag(**lookup, flag="ignore")
            row.flag = "ignore"
            session.add(row)
        elif mi:
            mi.flag = "ignore"
            mi.is_override = True
            mi.updated_at = datetime.utcnow()
            session.add(mi)
        session.delete(o)
        session.commit()
        return _recalculate_tier_locked(session, session.get(Instance, instance_id), quality_id)


def delete_instance(session: Session, instance_id: int) -> None:
    """Deletes the instance and everything stored for it."""
    with instance_lock(instance_id, timeout=120):
        for model in (OutlierFlag, MediaItem, SeasonFlag, EpisodeFlag, TierCalculation,
                      QualityTierOverride, ChangeQueueItem, TierCeiling, CachedFile):
            for row in _rows(session, model, instance_id):
                session.delete(row)
        instance = session.get(Instance, instance_id)
        if instance:
            session.delete(instance)
        session.commit()
