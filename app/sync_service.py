from collections import defaultdict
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
)

SIZE_TOLERANCE = 0.5  # MB/min — ignore differences smaller than this when deciding to queue a change


def _buffer_for_tier(session: Session, instance: Instance, quality_id: int) -> float:
    override = session.exec(
        select(QualityTierOverride).where(
            QualityTierOverride.instance_id == instance.id,
            QualityTierOverride.quality_id == quality_id,
        )
    ).first()
    return override.buffer_pct if override else instance.buffer_pct


def _sync_media_items(session: Session, instance: Instance) -> dict[int, MediaItem]:
    """Upsert MediaItem rows; new items get the instance's default flag. Returns a
    lookup by external_id."""
    remote_items = arr_client.get_media_items(instance)
    existing = {
        mi.external_id: mi
        for mi in session.exec(select(MediaItem).where(MediaItem.instance_id == instance.id))
    }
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
            session.add(mi)
        else:
            mi.title = ri["title"]
            mi.year = ri["year"]
        result[ri["external_id"]] = mi
    session.commit()
    for mi in result.values():
        session.refresh(mi)
    return result


def _effective_flag(mi: MediaItem, f: "arr_client.FileRecord", season_flags: dict, episode_flags: dict) -> str:
    """Resolves episode -> season -> show inheritance for Sonarr files. Radarr
    files (no season_number) just use the show/movie's own flag."""
    if f.season_number is None:
        return mi.flag
    ep_override = episode_flags.get((mi.external_id, f.season_number, f.episode_number))
    if ep_override:
        return ep_override
    season_override = season_flags.get((mi.external_id, f.season_number))
    if season_override:
        return season_override
    return mi.flag


def run_scan(session: Session, instance: Instance) -> str:
    """Runs one full sync + recalculation pass for an instance. Returns a short status string."""
    try:
        items_by_ext_id = _sync_media_items(session, instance)
        files = arr_client.get_files(instance)
        definitions = arr_client.get_quality_definitions(instance)
    except Exception as e:  # noqa: BLE001
        instance.last_scan_status = f"error: {e}"
        instance.last_scan_at = datetime.utcnow()
        session.add(instance)
        session.commit()
        return instance.last_scan_status

    season_flags = {
        (sf.series_external_id, sf.season_number): sf.flag
        for sf in session.exec(select(SeasonFlag).where(SeasonFlag.instance_id == instance.id))
    }
    episode_flags = {
        (ef.series_external_id, ef.season_number, ef.episode_number): ef.flag
        for ef in session.exec(select(EpisodeFlag).where(EpisodeFlag.instance_id == instance.id))
    }

    # bump file_count + drop stale outliers before recomputing (dismissed ones are
    # kept as a permanent "don't re-flag this" marker — see dismissed_signatures below)
    for mi in items_by_ext_id.values():
        mi.file_count = 0
    old_outliers = session.exec(select(OutlierFlag).where(OutlierFlag.instance_id == instance.id)).all()
    dismissed_signatures = {
        (o.media_item_id, o.quality_id, o.season_number, o.episode_number)
        for o in old_outliers if o.dismissed
    }
    for o in old_outliers:
        if not o.dismissed:
            session.delete(o)
    session.commit()

    # group scan-eligible files by quality tier
    by_quality: dict[int, list[tuple[float, arr_client.FileRecord]]] = defaultdict(list)
    for f in files:
        mi = items_by_ext_id.get(f.media_external_id)
        if mi is None:
            continue
        mi.file_count += 1
        if _effective_flag(mi, f, season_flags, episode_flags) != "scan":
            continue
        br = f.bitrate_mb_per_min
        if br is None:
            continue
        by_quality[f.quality_id].append((br, f))
    session.add_all(items_by_ext_id.values())
    session.commit()

    definitions_by_qid = {d["quality"]["id"]: d for d in definitions}
    changes_made = 0

    for quality_id, pairs in by_quality.items():
        if quality_id not in definitions_by_qid:
            continue
        if len(pairs) < instance.min_sample_size:
            # Below the configured threshold — skip this tier entirely rather
            # than compute anything from too few samples.
            continue
        definition = definitions_by_qid[quality_id]
        values = [v for v, _ in pairs]

        # Above the threshold, leniency still tapers from 2.0x (right at the
        # threshold) down to 1.0x (5x the threshold) — widens both the outlier
        # fence and the anchoring margin below, without ever skipping a tier.
        leniency = calculator.small_sample_leniency(len(values), instance.min_sample_size)
        effective_stdev_mult = leniency
        stats = calculator.compute_tier_stats(values, stdev_multiplier=effective_stdev_mult)
        if stats is None:
            continue

        def _signature(f, _qid=quality_id):
            mi = items_by_ext_id.get(f.media_external_id)
            return (mi.id if mi else 0, _qid, f.season_number, f.episode_number)

        # Fold dismissed outliers back into the values used for min/max — this is
        # the "dismiss = fully in the pool" behavior. Computed BEFORE creating
        # new outlier flags below so their "feeds min/max" display reflects the
        # actual adjusted range, not the raw pre-dismissal fence.
        included_values = calculator.resolve_inlier_values(
            pairs, stats, lambda f: _signature(f) in dismissed_signatures
        )
        adj_min, adj_max = min(included_values), max(included_values)

        outlier_refs = calculator.find_outliers(pairs, stats)
        for f in outlier_refs:
            mi = items_by_ext_id.get(f.media_external_id)
            sig = _signature(f)
            if sig in dismissed_signatures:
                # user already dismissed this exact file — it's folded back into
                # the min/max calc above, just not re-flagged
                continue
            base_title = mi.title if mi else "?"
            # For Sonarr, fold the season into the item label ("Show (S01)") since
            # a single show can have outlier episodes across several seasons.
            display_title = f"{base_title} (S{f.season_number:02d})" if f.season_number is not None else base_title
            session.add(OutlierFlag(
                instance_id=instance.id,
                media_item_id=mi.id if mi else 0,
                media_title=display_title,
                file_title=f.file_title,
                quality_id=quality_id,
                quality_name=f.quality_name,
                bitrate_mb_min=round(f.bitrate_mb_per_min, 1),
                tier_median=round(stats.median, 1),
                tier_low_bound=round(stats.low_bound, 1),
                tier_high_bound=round(stats.high_bound, 1),
                tier_inlier_min=round(adj_min, 1),
                tier_inlier_max=round(adj_max, 1),
                season_number=f.season_number,
                episode_number=f.episode_number,
                video_codec=f.video_codec,
            ))

        buffer_pct = _buffer_for_tier(session, instance, quality_id)
        new_min, new_max = calculator.anchored_min_max(adj_min, adj_max, stats.anchor_margin, buffer_pct)
        old_min = definition.get("minSize") or 0
        old_max = definition.get("maxSize") or 0
        has_preferred = "preferredSize" in definition and definition["preferredSize"] is not None
        old_preferred = definition.get("preferredSize")
        # Preferred stays on the plain fence-based mean — NOT dismissed-inclusive
        # like min/max. Dismissing something says "let this define the outer
        # bounds", not "treat it as the typical file" for the preferred target.
        new_preferred = round(stats.inlier_mean, 1) if has_preferred else None

        # Persist what was calculated on *every* scan, regardless of whether it
        # differs from what's live — otherwise a tier that converges (or was
        # already approved) just silently vanishes from view with no trace of
        # what it actually computed to.
        existing_calc = session.exec(
            select(TierCalculation).where(
                TierCalculation.instance_id == instance.id, TierCalculation.quality_id == quality_id,
            )
        ).first()
        calc_fields = dict(
            quality_name=definition.get("title", str(quality_id)),
            calculated_min=new_min, calculated_max=new_max, calculated_preferred=new_preferred,
            sample_count=stats.count, leniency=round(leniency, 2), core_size=stats.core_size,
            computed_at=datetime.utcnow(),
        )
        if existing_calc:
            for k, v in calc_fields.items():
                setattr(existing_calc, k, v)
            session.add(existing_calc)
        else:
            session.add(TierCalculation(instance_id=instance.id, quality_id=quality_id, **calc_fields))

        min_changed = abs(new_min - (old_min or 0)) > SIZE_TOLERANCE
        max_changed = abs(new_max - (old_max or 0)) > SIZE_TOLERANCE
        pref_changed = has_preferred and old_preferred is not None and abs(new_preferred - old_preferred) > SIZE_TOLERANCE

        # There should only ever be one *pending* row per (instance, tier) — reuse
        # it instead of stacking a new one on every scan.
        existing_pending = session.exec(
            select(ChangeQueueItem).where(
                ChangeQueueItem.instance_id == instance.id,
                ChangeQueueItem.quality_id == quality_id,
                ChangeQueueItem.status == "pending",
            )
        ).first()

        if not (min_changed or max_changed or pref_changed):
            # Values are back in line with what's live — any stale pending
            # suggestion for this tier is no longer relevant.
            if existing_pending:
                session.delete(existing_pending)
                session.commit()
            continue

        if existing_pending:
            queue_item = existing_pending
            queue_item.quality_name = definition.get("title", str(quality_id))
            queue_item.old_min, queue_item.old_max, queue_item.old_preferred = old_min, old_max, old_preferred
            queue_item.new_min, queue_item.new_max, queue_item.new_preferred = new_min, new_max, new_preferred
            queue_item.sample_count = stats.count
            queue_item.created_at = datetime.utcnow()  # bump so it reflects the latest scan
        else:
            queue_item = ChangeQueueItem(
                instance_id=instance.id,
                quality_id=quality_id,
                quality_name=definition.get("title", str(quality_id)),
                old_min=old_min, old_max=old_max, old_preferred=old_preferred,
                new_min=new_min, new_max=new_max, new_preferred=new_preferred,
                sample_count=stats.count,
                status="pending",
            )

        if instance.auto_apply:
            updated_def = dict(definition)
            updated_def["minSize"] = new_min
            updated_def["maxSize"] = new_max
            if has_preferred:
                updated_def["preferredSize"] = new_preferred
            try:
                arr_client.update_quality_definition(instance, updated_def)
                queue_item.status = "auto_applied"
                queue_item.resolved_at = datetime.utcnow()
                changes_made += 1
            except Exception as e:  # noqa: BLE001
                queue_item.status = "pending"
                queue_item.quality_name += f" (auto-apply failed: {e})"

        session.add(queue_item)

    instance.last_scan_at = datetime.utcnow()
    instance.last_scan_status = f"ok — {changes_made} tier(s) auto-applied" if instance.auto_apply else "ok"
    session.add(instance)
    session.commit()
    return instance.last_scan_status
