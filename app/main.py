from datetime import datetime

from fastapi import FastAPI, Request, Depends, Form
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlmodel import Session, select

from app import arr_client, scheduler
from app.db import init_db, get_session
from app.models import (
    Instance, MediaItem, ChangeQueueItem, OutlierFlag, QualityTierOverride,
    SeasonFlag, EpisodeFlag, TierCalculation,
)
from app.sync_service import run_scan

app = FastAPI(title="Calibrarr")
templates = Jinja2Templates(directory="app/templates")
app.mount("/static", StaticFiles(directory="app/static"), name="static")


@app.middleware("http")
async def no_cache_dynamic_pages(request: Request, call_next):
    """Every dynamic (non-static) page here reflects live DB state that changes
    on every action — flag toggles, scans, queue approvals. Without this, a
    browser's back/forward cache (or an aggressive proxy) can serve a stale
    render after a POST redirect, which looks exactly like "my change didn't
    take effect" even though it did."""
    response = await call_next(request)
    if not request.url.path.startswith("/static"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    return response


@app.on_event("startup")
def on_startup():
    init_db()
    scheduler.start()


# ---------------------------------------------------------------- instances
@app.get("/")
def root():
    return RedirectResponse("/instances")


@app.get("/instances")
def list_instances(request: Request, session: Session = Depends(get_session)):
    instances = session.exec(select(Instance)).all()
    pending_counts = {}
    for inst in instances:
        pending_counts[inst.id] = len(session.exec(
            select(ChangeQueueItem).where(
                ChangeQueueItem.instance_id == inst.id,
                ChangeQueueItem.status == "pending",
            )
        ).all())
    return templates.TemplateResponse("instances.html", {
        "request": request, "instances": instances, "pending_counts": pending_counts,
    })


@app.post("/instances")
def create_instance(
    name: str = Form(...), type: str = Form(...), base_url: str = Form(...),
    api_key: str = Form(...), session: Session = Depends(get_session),
):
    inst = Instance(name=name, type=type, base_url=base_url, api_key=api_key)
    session.add(inst)
    session.commit()
    session.refresh(inst)
    scheduler.reschedule_instance(inst)
    return RedirectResponse(f"/instances/{inst.id}", status_code=303)


@app.get("/instances/{instance_id}")
def view_instance(instance_id: int, request: Request, session: Session = Depends(get_session)):
    inst = session.get(Instance, instance_id)
    conn_status = None
    definitions = []
    try:
        conn_status = arr_client.test_connection(inst)
        definitions = arr_client.get_quality_definitions(inst)
    except Exception as e:  # noqa: BLE001
        conn_status = f"unreachable ({e})"

    overrides = {
        o.quality_id: o.buffer_pct
        for o in session.exec(select(QualityTierOverride).where(QualityTierOverride.instance_id == instance_id))
    }
    last_calcs = {
        c.quality_id: c
        for c in session.exec(select(TierCalculation).where(TierCalculation.instance_id == instance_id))
    }
    pending = session.exec(
        select(ChangeQueueItem).where(ChangeQueueItem.instance_id == instance_id, ChangeQueueItem.status == "pending")
    ).all()
    outlier_count = len(session.exec(
        select(OutlierFlag).where(OutlierFlag.instance_id == instance_id, OutlierFlag.dismissed == False)  # noqa: E712
    ).all())
    media_count = len(session.exec(select(MediaItem).where(MediaItem.instance_id == instance_id)).all())

    tiers = []
    for d in definitions:
        qid = d["quality"]["id"]
        calc = last_calcs.get(qid)
        tiers.append({
            "quality_id": qid,
            "name": d.get("title", d["quality"].get("name")),
            "min": d.get("minSize"),
            "max": d.get("maxSize"),
            "preferred": d.get("preferredSize"),
            "buffer_pct": overrides.get(qid, inst.buffer_pct),
            "override": qid in overrides,
            "calc": calc,
        })

    return templates.TemplateResponse("instance_detail.html", {
        "request": request, "inst": inst, "conn_status": conn_status, "tiers": tiers,
        "pending_count": len(pending), "outlier_count": outlier_count, "media_count": media_count,
    })


@app.post("/instances/{instance_id}/settings")
def update_instance_settings(
    instance_id: int,
    auto_apply: bool = Form(False),
    default_new_item_flag: str = Form("scan"),
    buffer_pct: float = Form(5.0),
    scan_interval_minutes: int = Form(1440),
    min_sample_size: int = Form(3),
    session: Session = Depends(get_session),
):
    inst = session.get(Instance, instance_id)
    inst.auto_apply = auto_apply
    inst.default_new_item_flag = default_new_item_flag
    inst.buffer_pct = buffer_pct
    inst.scan_interval_minutes = scan_interval_minutes
    inst.min_sample_size = min_sample_size
    session.add(inst)
    session.commit()
    scheduler.reschedule_instance(inst)
    return RedirectResponse(f"/instances/{instance_id}", status_code=303)


@app.post("/instances/{instance_id}/delete")
def delete_instance(instance_id: int, session: Session = Depends(get_session)):
    scheduler.unschedule_instance(instance_id)
    inst = session.get(Instance, instance_id)
    if inst:
        session.delete(inst)
        session.commit()
    return RedirectResponse("/instances", status_code=303)


@app.post("/instances/{instance_id}/scan-now")
def scan_now(instance_id: int, session: Session = Depends(get_session)):
    inst = session.get(Instance, instance_id)
    run_scan(session, inst)
    return RedirectResponse(f"/instances/{instance_id}", status_code=303)


# ---------------------------------------------------------------- media items
@app.get("/instances/{instance_id}/media")
def media_list(instance_id: int, request: Request, session: Session = Depends(get_session)):
    inst = session.get(Instance, instance_id)

    if inst.type != "sonarr":
        items = session.exec(
            select(MediaItem).where(MediaItem.instance_id == instance_id).order_by(MediaItem.title)
        ).all()
        return templates.TemplateResponse("media.html", {"request": request, "inst": inst, "items": items})

    # Sonarr: build the nested show -> season -> episode tree with resolved
    # (inherited or overridden) flags at every level.
    try:
        tree = arr_client.get_show_tree(inst)
    except Exception as e:  # noqa: BLE001
        return templates.TemplateResponse("media_sonarr.html", {
            "request": request, "inst": inst, "shows": [], "error": str(e),
        })

    show_items = {
        mi.external_id: mi
        for mi in session.exec(select(MediaItem).where(MediaItem.instance_id == instance_id))
    }
    season_flags = {
        (sf.series_external_id, sf.season_number): sf.flag
        for sf in session.exec(select(SeasonFlag).where(SeasonFlag.instance_id == instance_id))
    }
    episode_flags = {
        (ef.series_external_id, ef.season_number, ef.episode_number): ef.flag
        for ef in session.exec(select(EpisodeFlag).where(EpisodeFlag.instance_id == instance_id))
    }

    shows = []
    for s in tree:
        mi = show_items.get(s["external_id"])
        show_flag = mi.flag if mi else inst.default_new_item_flag
        seasons = []
        show_episode_states: set[str] = set()
        for season_num, episodes in s["seasons"].items():
            season_override = season_flags.get((s["external_id"], season_num))
            season_effective = season_override or show_flag
            eps = []
            season_episode_states: set[str] = set()
            for ep in episodes:
                ep_override = episode_flags.get((s["external_id"], season_num, ep["episode_number"]))
                ep_effective = ep_override or season_effective
                eps.append({**ep, "override": ep_override, "effective": ep_effective})
                season_episode_states.add(ep_effective)
            show_episode_states |= season_episode_states
            # a season's own "state" reflects the actual uniform value of its
            # episodes when they agree (NOT the season's inherited/override flag,
            # which can lag behind if every episode was ignored individually)
            if len(season_episode_states) > 1:
                season_state = "mixed"
            elif season_episode_states:
                season_state = next(iter(season_episode_states))
            else:
                season_state = season_effective
            seasons.append({
                "season_number": season_num,
                "override": season_override,
                "effective": season_effective,
                "state": season_state,
                "episodes": eps,
            })
        if len(show_episode_states) > 1:
            show_state = "mixed"
        elif show_episode_states:
            show_state = next(iter(show_episode_states))
        else:
            show_state = show_flag
        shows.append({
            "external_id": s["external_id"],
            "title": s["title"],
            "year": s["year"],
            "flag": show_flag,
            "is_override": mi.is_override if mi else False,
            "state": show_state,
            "media_item_id": mi.id if mi else None,
            "seasons": seasons,
        })

    return templates.TemplateResponse("media_sonarr.html", {
        "request": request, "inst": inst, "shows": shows, "error": None,
    })


@app.post("/instances/{instance_id}/media/{item_id}/flag")
def set_media_flag(instance_id: int, item_id: int, flag: str = Form(...), session: Session = Depends(get_session)):
    """Sets the show's (or movie's) own flag. flag="inherit" resets it back to
    the instance's default-for-new-items behavior. For Sonarr shows, this
    applies to every season/episode underneath regardless of what was
    individually set before — any season/episode overrides are cleared so the
    show-level setting actually takes effect uniformly rather than being
    silently shadowed by a stale override."""
    mi = session.get(MediaItem, item_id)
    if mi and mi.instance_id == instance_id:
        if flag == "inherit":
            inst = session.get(Instance, instance_id)
            mi.flag = inst.default_new_item_flag if inst else "scan"
            mi.is_override = False
        else:
            mi.flag = flag
            mi.is_override = True
        mi.updated_at = datetime.utcnow()
        session.add(mi)
        for sf in session.exec(select(SeasonFlag).where(
            SeasonFlag.instance_id == instance_id, SeasonFlag.series_external_id == mi.external_id,
        )):
            session.delete(sf)
        for ef in session.exec(select(EpisodeFlag).where(
            EpisodeFlag.instance_id == instance_id, EpisodeFlag.series_external_id == mi.external_id,
        )):
            session.delete(ef)
        session.commit()
    return RedirectResponse(f"/instances/{instance_id}/media", status_code=303)


def _upsert_flag_row(session: Session, model, lookup: dict, flag: str):
    """Shared upsert/clear logic for SeasonFlag and EpisodeFlag: flag="inherit"
    deletes the override row, otherwise creates/updates it."""
    existing = session.exec(select(model).filter_by(**lookup)).first()
    if flag == "inherit":
        if existing:
            session.delete(existing)
    elif existing:
        existing.flag = flag
        session.add(existing)
    else:
        session.add(model(**lookup, flag=flag))
    session.commit()


@app.post("/instances/{instance_id}/season-flag")
def set_season_flag(
    instance_id: int, series_external_id: int = Form(...), season_number: int = Form(...),
    flag: str = Form(...), session: Session = Depends(get_session),
):
    """Setting a season's flag (including back to "inherit") applies to every
    episode in that season regardless of what was individually set before —
    any per-episode overrides underneath it are cleared so the season-level
    setting isn't silently shadowed."""
    _upsert_flag_row(session, SeasonFlag, {
        "instance_id": instance_id, "series_external_id": series_external_id, "season_number": season_number,
    }, flag)
    for ef in session.exec(select(EpisodeFlag).where(
        EpisodeFlag.instance_id == instance_id,
        EpisodeFlag.series_external_id == series_external_id,
        EpisodeFlag.season_number == season_number,
    )):
        session.delete(ef)
    session.commit()
    return RedirectResponse(f"/instances/{instance_id}/media", status_code=303)


@app.post("/instances/{instance_id}/episode-flag")
def set_episode_flag(
    instance_id: int, series_external_id: int = Form(...), season_number: int = Form(...),
    episode_number: int = Form(...), flag: str = Form(...), session: Session = Depends(get_session),
):
    _upsert_flag_row(session, EpisodeFlag, {
        "instance_id": instance_id, "series_external_id": series_external_id,
        "season_number": season_number, "episode_number": episode_number,
    }, flag)
    return RedirectResponse(f"/instances/{instance_id}/media", status_code=303)


# ---------------------------------------------------------------- quality tiers / review queue
@app.get("/instances/{instance_id}/queue")
def review_queue(instance_id: int, request: Request, session: Session = Depends(get_session)):
    inst = session.get(Instance, instance_id)
    queue = session.exec(
        select(ChangeQueueItem)
        .where(ChangeQueueItem.instance_id == instance_id)
        .order_by(ChangeQueueItem.created_at.desc())
    ).all()
    return templates.TemplateResponse("queue.html", {"request": request, "inst": inst, "queue": queue})


@app.post("/instances/{instance_id}/queue/clear")
def clear_queue(instance_id: int, session: Session = Depends(get_session)):
    items = session.exec(select(ChangeQueueItem).where(ChangeQueueItem.instance_id == instance_id)).all()
    for it in items:
        session.delete(it)
    session.commit()
    return RedirectResponse(f"/instances/{instance_id}/queue", status_code=303)


@app.post("/queue/{queue_id}/approve")
def approve_change(queue_id: int, session: Session = Depends(get_session)):
    qi = session.get(ChangeQueueItem, queue_id)
    inst = session.get(Instance, qi.instance_id)
    definitions = {d["quality"]["id"]: d for d in arr_client.get_quality_definitions(inst)}
    definition = definitions.get(qi.quality_id)
    if definition:
        definition["minSize"] = qi.new_min
        definition["maxSize"] = qi.new_max
        if qi.new_preferred is not None and "preferredSize" in definition:
            definition["preferredSize"] = qi.new_preferred
        arr_client.update_quality_definition(inst, definition)
        qi.status = "applied"
        qi.resolved_at = datetime.utcnow()
        session.add(qi)
        session.commit()
    return RedirectResponse(f"/instances/{qi.instance_id}/queue", status_code=303)


@app.post("/queue/{queue_id}/reject")
def reject_change(queue_id: int, session: Session = Depends(get_session)):
    qi = session.get(ChangeQueueItem, queue_id)
    qi.status = "rejected"
    qi.resolved_at = datetime.utcnow()
    session.add(qi)
    session.commit()
    return RedirectResponse(f"/instances/{qi.instance_id}/queue", status_code=303)


# ---------------------------------------------------------------- outliers
@app.get("/instances/{instance_id}/outliers")
def outliers_list(instance_id: int, request: Request, session: Session = Depends(get_session)):
    inst = session.get(Instance, instance_id)
    outliers = session.exec(
        select(OutlierFlag)
        .where(OutlierFlag.instance_id == instance_id, OutlierFlag.dismissed == False)  # noqa: E712
        .order_by(OutlierFlag.detected_at.desc())
    ).all()
    dismissed = session.exec(
        select(OutlierFlag)
        .where(OutlierFlag.instance_id == instance_id, OutlierFlag.dismissed == True)  # noqa: E712
        .order_by(OutlierFlag.detected_at.desc())
    ).all()
    return templates.TemplateResponse("outliers.html", {
        "request": request, "inst": inst, "outliers": outliers, "dismissed": dismissed,
    })


@app.post("/outliers/{outlier_id}/dismiss")
def dismiss_outlier(outlier_id: int, session: Session = Depends(get_session)):
    """Suppresses this one file from being re-flagged on future scans, but keeps
    it in the scan pool — it still counts toward the tier's min/max."""
    o = session.get(OutlierFlag, outlier_id)
    o.dismissed = True
    session.add(o)
    session.commit()
    return RedirectResponse(f"/instances/{o.instance_id}/outliers", status_code=303)


@app.post("/outliers/{outlier_id}/undismiss")
def undismiss_outlier(outlier_id: int, session: Session = Depends(get_session)):
    """Removes the suppression — if the file is still an outlier next scan, it'll
    be flagged again."""
    o = session.get(OutlierFlag, outlier_id)
    instance_id = o.instance_id
    session.delete(o)
    session.commit()
    return RedirectResponse(f"/instances/{instance_id}/outliers", status_code=303)


@app.post("/instances/{instance_id}/outliers/bulk-undismiss")
def bulk_undismiss_outliers(
    instance_id: int, outlier_ids: list[int] = Form(default=[]), session: Session = Depends(get_session),
):
    for oid in outlier_ids:
        o = session.get(OutlierFlag, oid)
        if o and o.instance_id == instance_id:
            session.delete(o)
    session.commit()
    return RedirectResponse(f"/instances/{instance_id}/outliers", status_code=303)


@app.post("/outliers/{outlier_id}/set-ignore")
def outlier_set_ignore(outlier_id: int, session: Session = Depends(get_session)):
    """Excludes the underlying episode/show entirely from the scan pool — it no
    longer influences the tier's min/max at all."""
    o = session.get(OutlierFlag, outlier_id)
    mi = session.get(MediaItem, o.media_item_id)
    if mi:
        if o.season_number is not None and o.episode_number is not None:
            _upsert_flag_row(session, EpisodeFlag, {
                "instance_id": o.instance_id, "series_external_id": mi.external_id,
                "season_number": o.season_number, "episode_number": o.episode_number,
            }, "ignore")
        else:
            mi.flag = "ignore"
            mi.is_override = True
            mi.updated_at = datetime.utcnow()
            session.add(mi)
    instance_id = o.instance_id
    session.delete(o)  # excluded from the pool now, so it can't re-trigger anyway
    session.commit()
    return RedirectResponse(f"/instances/{instance_id}/outliers", status_code=303)


# ---------------------------------------------------------------- per-tier buffer overrides
@app.post("/instances/{instance_id}/tier-override")
def set_tier_override(instance_id: int, quality_id: int = Form(...), buffer_pct: float = Form(...), session: Session = Depends(get_session)):
    existing = session.exec(
        select(QualityTierOverride).where(
            QualityTierOverride.instance_id == instance_id,
            QualityTierOverride.quality_id == quality_id,
        )
    ).first()
    if existing:
        existing.buffer_pct = buffer_pct
        session.add(existing)
    else:
        session.add(QualityTierOverride(instance_id=instance_id, quality_id=quality_id, buffer_pct=buffer_pct))
    session.commit()
    return RedirectResponse(f"/instances/{instance_id}", status_code=303)
