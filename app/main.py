import json
import math
import os
from collections import defaultdict
from datetime import datetime
from urllib.parse import quote, urlparse

from fastapi import FastAPI, Request, Depends, Form, HTTPException
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlmodel import Session, select

from app import arr_client, scheduler, sync_service
from app.db import init_db, get_session
from app.models import (
    Instance, MediaItem, ChangeQueueItem, OutlierFlag, QualityTierOverride,
    SeasonFlag, EpisodeFlag, TierCalculation, TierCeiling, CachedFile,
)

app = FastAPI(title="Calibrarr")
templates = Jinja2Templates(directory="app/templates")
app.mount("/static", StaticFiles(directory="app/static"), name="static")

# Extra host[:port] values accepted for form posts, for reverse proxies that
# rewrite the Host header.
TRUSTED_HOSTS = {
    h.strip().lower() for h in os.environ.get("CALIBRARR_TRUSTED_HOSTS", "").split(",") if h.strip()
}


def _same_origin(request: Request) -> bool:
    """CSRF check: a form post must come from a Calibrarr page. Requests with no
    browser origin headers at all (curl, scripts) are allowed."""
    site = request.headers.get("sec-fetch-site")
    if site in ("same-origin", "none"):
        return True
    origin = request.headers.get("origin") or request.headers.get("referer")
    if not origin:
        return site is None
    allowed = TRUSTED_HOSTS | {
        request.headers.get(h, "").lower() for h in ("host", "x-forwarded-host")
    }
    host = urlparse(origin).netloc.lower()
    return bool(host) and host in allowed


@app.middleware("http")
async def protect_and_disable_cache(request: Request, call_next):
    """Rejects cross-site form posts, and stops browsers/proxies caching dynamic
    pages (they reflect live DB state)."""
    if request.method not in ("GET", "HEAD", "OPTIONS") and not _same_origin(request):
        return PlainTextResponse(
            "Request blocked: it didn't come from this site. Behind a reverse proxy, "
            "set CALIBRARR_TRUSTED_HOSTS.", status_code=403,
        )
    response = await call_next(request)
    if not request.url.path.startswith("/static"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    return response


@app.exception_handler(sync_service.Busy)
async def busy_handler(request: Request, exc: sync_service.Busy):
    return JSONResponse({"detail": str(exc)}, status_code=409)


@app.on_event("startup")
def on_startup():
    init_db()
    scheduler.start()


@app.get("/health")
def health():
    return {"status": "ok"}


# ---------------------------------------------------------------- helpers
def _check(condition: bool, message: str):
    if not condition:
        raise HTTPException(400, message)


def _number(value: float, name: str, low: float, high: float):
    _check(math.isfinite(value) and low <= value <= high, f"{name} must be between {low:g} and {high:g}.")


def _instance(session: Session, instance_id: int) -> Instance:
    inst = session.get(Instance, instance_id)
    if not inst:
        raise HTTPException(404, "Instance not found.")
    return inst


def _back(path: str, message: str = "") -> RedirectResponse:
    return RedirectResponse(f"{path}?msg={quote(message)}" if message else path, status_code=303)


def _page(request: Request, template: str, **context):
    context.update(request=request, message=request.query_params.get("msg", ""))
    return templates.TemplateResponse(template, context)


def _check_version(session: Session, inst: Instance) -> str:
    """Returns the connection status text and records whether it's supported."""
    try:
        arr_client.ensure_supported(inst)
        status = inst.app_version
    except arr_client.UnsupportedVersion:
        status = inst.app_version
    except Exception as e:  # noqa: BLE001
        return f"unreachable ({e})"
    session.add(inst)
    session.commit()
    session.refresh(inst)
    return status


def _clean_url(base_url: str) -> str:
    url = base_url.strip().rstrip("/")
    parsed = urlparse(url)
    _check(parsed.scheme in ("http", "https") and bool(parsed.netloc), "Base URL must start with http:// or https://.")
    return url


# ---------------------------------------------------------------- instances
@app.get("/")
def root():
    return RedirectResponse("/instances")


@app.get("/instances")
def list_instances(request: Request, session: Session = Depends(get_session)):
    instances = session.exec(select(Instance)).all()
    pending_counts = {
        inst.id: len(session.exec(select(ChangeQueueItem).where(
            ChangeQueueItem.instance_id == inst.id, ChangeQueueItem.status == "pending",
        )).all())
        for inst in instances
    }
    return _page(request, "instances.html", instances=instances, pending_counts=pending_counts)


@app.post("/instances")
def create_instance(
    name: str = Form(...), type: str = Form(...), base_url: str = Form(...),
    api_key: str = Form(...), session: Session = Depends(get_session),
):
    _check(type in arr_client.SIZE_LIMITS, "Type must be radarr or sonarr.")
    _check(bool(name.strip()) and bool(api_key.strip()), "Name and API key are required.")
    inst = Instance(name=name.strip(), type=type, base_url=_clean_url(base_url), api_key=api_key.strip())
    session.add(inst)
    session.commit()
    session.refresh(inst)
    _check_version(session, inst)
    scheduler.reschedule_instance(inst)
    return _back(f"/instances/{inst.id}")


@app.get("/instances/{instance_id}")
def view_instance(instance_id: int, request: Request, session: Session = Depends(get_session)):
    inst = _instance(session, instance_id)
    conn_status = _check_version(session, inst)
    definitions = []
    if not inst.unsupported:
        try:
            definitions = arr_client.get_quality_definitions(inst)
        except Exception as e:  # noqa: BLE001
            conn_status = f"unreachable ({e})"

    def rows(model):
        return session.exec(select(model).where(model.instance_id == instance_id)).all()

    overrides = {o.quality_id: o.buffer_pct for o in rows(QualityTierOverride)}
    ceilings = {c.quality_id: c.max_size for c in rows(TierCeiling)}
    last_calcs = {c.quality_id: c for c in rows(TierCalculation)}
    tiers = []
    for d in definitions:
        qid = d["quality"]["id"]
        tiers.append({
            "quality_id": qid,
            "name": d.get("title", d["quality"].get("name")),
            "min": d.get("minSize"),
            "max": d.get("maxSize"),
            "preferred": d.get("preferredSize"),
            "buffer_pct": overrides.get(qid, inst.buffer_pct),
            "override": qid in overrides,
            "ceiling": ceilings.get(qid),
            "calc": last_calcs.get(qid),
        })

    return _page(
        request, "instance_detail.html", inst=inst, conn_status=conn_status, tiers=tiers,
        size_limit=arr_client.SIZE_LIMITS[inst.type],
        scanning=sync_service.is_scanning(instance_id),
        pending_count=sum(q.status == "pending" for q in rows(ChangeQueueItem)),
        outlier_count=sum(not o.dismissed for o in rows(OutlierFlag)),
        media_count=len(rows(MediaItem)),
    )


@app.get("/instances/{instance_id}/status")
def instance_status(instance_id: int):
    return {"scanning": sync_service.is_scanning(instance_id)}


@app.post("/instances/{instance_id}/settings")
def update_instance_settings(
    instance_id: int,
    auto_apply: bool = Form(False),
    default_new_item_flag: str = Form("scan"),
    buffer_pct: float = Form(5.0),
    scan_interval_minutes: int = Form(1440),
    min_sample_size: int = Form(3),
    min_diff_value: float = Form(0.5),
    min_diff_unit: str = Form("mbmin"),
    # Not sent while auto-apply is off (the inputs are disabled).
    review_threshold_value: float | None = Form(None),
    review_threshold_unit: str | None = Form(None),
    session: Session = Depends(get_session),
):
    inst = _instance(session, instance_id)
    _check(default_new_item_flag in ("scan", "ignore"), "Default flag must be scan or ignore.")
    _number(buffer_pct, "Buffer %", 0, 100)
    _number(scan_interval_minutes, "Scan interval", 15, 525600)
    _number(min_sample_size, "Minimum sample size", 1, 100000)
    _number(min_diff_value, "Minimum difference", 0, 2000)
    _check(min_diff_unit in ("mbmin", "pct"), "Unknown unit.")
    if review_threshold_value is not None:
        _number(review_threshold_value, "Review threshold", 0, 2000)
        inst.review_threshold_value = review_threshold_value
    if review_threshold_unit is not None:
        _check(review_threshold_unit in ("mbmin", "pct"), "Unknown unit.")
        inst.review_threshold_unit = review_threshold_unit
    inst.auto_apply = auto_apply
    inst.default_new_item_flag = default_new_item_flag
    inst.buffer_pct = buffer_pct
    inst.scan_interval_minutes = scan_interval_minutes
    inst.min_sample_size = min_sample_size
    inst.min_diff_value = min_diff_value
    inst.min_diff_unit = min_diff_unit
    session.add(inst)
    session.commit()
    session.refresh(inst)
    scheduler.reschedule_instance(inst)
    return _back(f"/instances/{instance_id}", "Settings saved.")


@app.post("/instances/{instance_id}/connection")
def update_connection(
    instance_id: int, name: str = Form(...), base_url: str = Form(...), api_key: str = Form(""),
    session: Session = Depends(get_session),
):
    inst = _instance(session, instance_id)
    url, key = _clean_url(base_url), api_key.strip()
    _check(bool(name.strip()), "Name is required.")
    # Never send the stored key to a new address without it being re-entered.
    _check(bool(key) or url == inst.base_url.rstrip("/"), "Enter the API key again when changing the URL.")
    with sync_service.instance_lock(instance_id):
        if url != inst.base_url.rstrip("/"):
            for row in session.exec(select(CachedFile).where(CachedFile.instance_id == instance_id)):
                session.delete(row)
            inst.app_version, inst.unsupported = None, False
        inst.name, inst.base_url = name.strip(), url
        if key:
            inst.api_key = key
        session.add(inst)
        session.commit()
    _check_version(session, inst)
    return _back(f"/instances/{instance_id}", "Connection saved.")


@app.post("/instances/{instance_id}/delete")
def delete_instance(instance_id: int, session: Session = Depends(get_session)):
    sync_service.delete_instance(session, instance_id)
    scheduler.unschedule_instance(instance_id)
    return _back("/instances")


@app.post("/instances/{instance_id}/scan-now")
def scan_now(instance_id: int, session: Session = Depends(get_session)):
    _instance(session, instance_id)
    if not sync_service.is_scanning(instance_id):
        scheduler.run_now(instance_id)
    return _back(f"/instances/{instance_id}")


# ---------------------------------------------------------------- media items
@app.get("/instances/{instance_id}/media")
def media_list(instance_id: int, request: Request, session: Session = Depends(get_session)):
    inst = _instance(session, instance_id)
    items = session.exec(
        select(MediaItem).where(MediaItem.instance_id == instance_id).order_by(MediaItem.title)
    ).all()
    if inst.type != "sonarr":
        return _page(request, "media.html", inst=inst, items=items)

    # Sonarr: show -> season -> episode tree, built from the last scan's cache.
    tree: dict[int, dict[int, list]] = defaultdict(lambda: defaultdict(list))
    cached = session.exec(select(CachedFile).where(CachedFile.instance_id == instance_id)).all()
    for f in cached:
        for number, title in json.loads(f.episodes_json):
            tree[f.media_external_id][f.season_number].append({
                "episode_number": number, "title": title,
                "size_bytes": f.size_bytes, "quality_name": f.quality_name,
            })
    season_flags = {
        (sf.series_external_id, sf.season_number): sf.flag
        for sf in session.exec(select(SeasonFlag).where(SeasonFlag.instance_id == instance_id))
    }
    episode_flags = {
        (ef.series_external_id, ef.season_number, ef.episode_number): ef.flag
        for ef in session.exec(select(EpisodeFlag).where(EpisodeFlag.instance_id == instance_id))
    }

    def combined(states: set, fallback: str) -> str:
        if len(states) > 1:
            return "mixed"
        return next(iter(states)) if states else fallback

    shows = []
    for mi in items:
        seasons, show_states = [], set()
        for season_num, episodes in sorted(tree.get(mi.external_id, {}).items()):
            season_override = season_flags.get((mi.external_id, season_num))
            season_effective = season_override or mi.flag
            eps, season_states = [], set()
            for ep in sorted(episodes, key=lambda e: e["episode_number"]):
                override = episode_flags.get((mi.external_id, season_num, ep["episode_number"]))
                effective = override or season_effective
                eps.append({**ep, "override": override, "effective": effective})
                season_states.add(effective)
            show_states |= season_states
            seasons.append({
                "season_number": season_num, "override": season_override, "effective": season_effective,
                "state": combined(season_states, season_effective), "episodes": eps,
            })
        shows.append({
            "external_id": mi.external_id, "title": mi.title, "year": mi.year, "flag": mi.flag,
            "is_override": mi.is_override, "state": combined(show_states, mi.flag),
            "media_item_id": mi.id, "seasons": seasons,
        })
    return _page(request, "media_sonarr.html", inst=inst, shows=shows, cached=bool(cached))


@app.post("/instances/{instance_id}/media/{item_id}/flag")
def set_media_flag(instance_id: int, item_id: int, flag: str = Form(...), session: Session = Depends(get_session)):
    """Sets the show's (or movie's) own flag. flag="inherit" resets it to the
    instance default. Season/episode overrides underneath are cleared."""
    _check(flag in ("scan", "ignore", "inherit"), "Unknown flag.")
    mi = session.get(MediaItem, item_id)
    if mi and mi.instance_id == instance_id:
        if flag == "inherit":
            mi.flag = _instance(session, instance_id).default_new_item_flag
            mi.is_override = False
        else:
            mi.flag = flag
            mi.is_override = True
        mi.updated_at = datetime.utcnow()
        session.add(mi)
        for model in (SeasonFlag, EpisodeFlag):
            for row in session.exec(select(model).where(
                model.instance_id == instance_id, model.series_external_id == mi.external_id,
            )):
                session.delete(row)
        session.commit()
    return _back(f"/instances/{instance_id}/media")


def _upsert_flag_row(session: Session, model, lookup: dict, flag: str):
    """flag="inherit" deletes the override row, otherwise creates/updates it."""
    _check(flag in ("scan", "ignore", "inherit"), "Unknown flag.")
    _instance(session, lookup["instance_id"])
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
    """Applies to every episode in the season: per-episode overrides are cleared."""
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
    return _back(f"/instances/{instance_id}/media")


@app.post("/instances/{instance_id}/episode-flag")
def set_episode_flag(
    instance_id: int, series_external_id: int = Form(...), season_number: int = Form(...),
    episode_number: int = Form(...), flag: str = Form(...), session: Session = Depends(get_session),
):
    _upsert_flag_row(session, EpisodeFlag, {
        "instance_id": instance_id, "series_external_id": series_external_id,
        "season_number": season_number, "episode_number": episode_number,
    }, flag)
    return _back(f"/instances/{instance_id}/media")


# ---------------------------------------------------------------- review queue / history
@app.get("/instances/{instance_id}/queue")
def review_queue(instance_id: int, request: Request, session: Session = Depends(get_session)):
    inst = _instance(session, instance_id)
    queue = session.exec(
        select(ChangeQueueItem)
        .where(ChangeQueueItem.instance_id == instance_id, ChangeQueueItem.hidden == False)  # noqa: E712
        .order_by(ChangeQueueItem.created_at.desc())
    ).all()
    return _page(request, "queue.html", inst=inst, queue=queue)


@app.get("/instances/{instance_id}/history")
def change_history(instance_id: int, request: Request, session: Session = Depends(get_session)):
    inst = _instance(session, instance_id)
    changes = session.exec(
        select(ChangeQueueItem)
        .where(ChangeQueueItem.instance_id == instance_id, ChangeQueueItem.status != "pending")
        .order_by(ChangeQueueItem.resolved_at.desc())
    ).all()
    return _page(request, "history.html", inst=inst, changes=changes)


@app.post("/instances/{instance_id}/queue/clear")
def clear_queue(instance_id: int, session: Session = Depends(get_session)):
    sync_service.clear_queue(session, instance_id)
    return _back(f"/instances/{instance_id}/queue")


def _queue_action(session: Session, queue_id: int, action, page: str):
    item = session.get(ChangeQueueItem, queue_id)
    if not item:
        raise HTTPException(404, "That change no longer exists.")
    instance_id = item.instance_id
    return _back(f"/instances/{instance_id}/{page}", action(session, queue_id))


@app.post("/queue/{queue_id}/approve")
def approve_change(queue_id: int, session: Session = Depends(get_session)):
    return _queue_action(session, queue_id, sync_service.approve_change, "queue")


@app.post("/queue/{queue_id}/reject")
def reject_change(queue_id: int, session: Session = Depends(get_session)):
    return _queue_action(session, queue_id, sync_service.reject_change, "queue")


@app.post("/queue/{queue_id}/revert")
def revert_change(queue_id: int, session: Session = Depends(get_session)):
    return _queue_action(session, queue_id, sync_service.revert_change, "history")


@app.post("/queue/{queue_id}/allow-again")
def allow_again(queue_id: int, session: Session = Depends(get_session)):
    """Lifts the block a rejected or reverted change puts on similar proposals."""
    item = session.get(ChangeQueueItem, queue_id)
    if not item or item.status not in ("rejected", "reverted"):
        raise HTTPException(404, "Nothing to allow.")
    item.status = "released"
    session.add(item)
    session.commit()
    return _back(f"/instances/{item.instance_id}/history", "It can be proposed again on the next scan.")


# ---------------------------------------------------------------- outliers
@app.get("/instances/{instance_id}/outliers")
def outliers_list(instance_id: int, request: Request, session: Session = Depends(get_session)):
    inst = _instance(session, instance_id)

    def rows(dismissed: bool):
        return session.exec(
            select(OutlierFlag)
            .where(OutlierFlag.instance_id == instance_id, OutlierFlag.dismissed == dismissed)
            .order_by(OutlierFlag.quality_name, OutlierFlag.media_title, OutlierFlag.episode_number)
        ).all()

    return _page(request, "outliers.html", inst=inst, outliers=rows(False), dismissed=rows(True))


def _outlier_action(session: Session, outlier_id: int, action):
    o = session.get(OutlierFlag, outlier_id)
    if not o:
        raise HTTPException(404, "That outlier no longer exists.")
    instance_id = o.instance_id
    return _back(f"/instances/{instance_id}/outliers", action(instance_id))


@app.post("/outliers/{outlier_id}/dismiss")
def dismiss_outlier(outlier_id: int, session: Session = Depends(get_session)):
    return _outlier_action(session, outlier_id, lambda _: sync_service.dismiss_outlier(session, outlier_id))


@app.post("/outliers/{outlier_id}/undismiss")
def undismiss_outlier(outlier_id: int, session: Session = Depends(get_session)):
    return _outlier_action(
        session, outlier_id, lambda iid: sync_service.undismiss_outliers(session, iid, [outlier_id]),
    )


@app.post("/instances/{instance_id}/outliers/bulk-undismiss")
def bulk_undismiss_outliers(
    instance_id: int, outlier_ids: list[int] = Form(default=[]), session: Session = Depends(get_session),
):
    message = sync_service.undismiss_outliers(session, instance_id, outlier_ids)
    return _back(f"/instances/{instance_id}/outliers", message)


@app.post("/outliers/{outlier_id}/set-ignore")
def outlier_set_ignore(outlier_id: int, session: Session = Depends(get_session)):
    return _outlier_action(session, outlier_id, lambda _: sync_service.ignore_outlier(session, outlier_id))


# ---------------------------------------------------------------- per-tier overrides
def _set_tier_row(session: Session, model, instance_id: int, quality_id: int, field: str, value):
    """Creates, updates or (value=None) removes a per-tier setting."""
    _instance(session, instance_id)
    existing = session.exec(select(model).where(
        model.instance_id == instance_id, model.quality_id == quality_id,
    )).first()
    if value is None:
        if existing:
            session.delete(existing)
    elif existing:
        setattr(existing, field, value)
        session.add(existing)
    else:
        session.add(model(instance_id=instance_id, quality_id=quality_id, **{field: value}))
    session.commit()


@app.post("/instances/{instance_id}/tier-override")
def set_tier_override(
    instance_id: int, quality_id: int = Form(...), buffer_pct: float = Form(...),
    session: Session = Depends(get_session),
):
    _number(buffer_pct, "Buffer %", 0, 100)
    _set_tier_row(session, QualityTierOverride, instance_id, quality_id, "buffer_pct", buffer_pct)
    return _back(f"/instances/{instance_id}")


@app.post("/instances/{instance_id}/tier-override/remove")
def remove_tier_override(instance_id: int, quality_id: int = Form(...), session: Session = Depends(get_session)):
    _set_tier_row(session, QualityTierOverride, instance_id, quality_id, "buffer_pct", None)
    return _back(f"/instances/{instance_id}")


@app.post("/instances/{instance_id}/tier-ceiling")
def set_tier_ceiling(
    instance_id: int, quality_id: int = Form(...), max_size: str = Form(""),
    session: Session = Depends(get_session),
):
    """A blank value removes the ceiling."""
    inst = _instance(session, instance_id)
    value = None
    if max_size.strip():
        try:
            value = float(max_size)
        except ValueError:
            raise HTTPException(400, "Ceiling must be a number.")
        _number(value, "Ceiling", 1, arr_client.SIZE_LIMITS[inst.type])
    _set_tier_row(session, TierCeiling, instance_id, quality_id, "max_size", value)
    return _back(f"/instances/{instance_id}")
