import random
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlmodel import select

from app import arr_client, scheduler, sync_service as service
from app.main import app
from app.models import (
    CachedFile, ChangeQueueItem, Instance, MediaItem, OutlierFlag, QualityTierOverride, TierCeiling,
)


def season_of_big_files(arr):
    random.seed(1)
    for _ in range(40):
        arr.add(random.gauss(35, 3), series=1)
    for i in range(10):
        arr.add(68 + i * 4 / 9, series=2)


def flags(session, dismissed=False):
    session.expire_all()
    return session.exec(select(OutlierFlag).where(OutlierFlag.dismissed == dismissed)).all()


def queue(session):
    session.expire_all()
    return session.exec(select(ChangeQueueItem).order_by(ChangeQueueItem.id)).all()


def big(session):
    return [o for o in flags(session) if o.bitrate_mb_min > 60]


def test_dismiss_recalculates_and_clears_covered_files(arr, session, instance):
    season_of_big_files(arr)
    service.run_scan(session, instance)
    assert len(big(session)) == 10
    assert service.dismiss_outlier(session, big(session)[0].id) == ""
    assert big(session) == []
    assert len(flags(session, dismissed=True)) == 1


def test_undismiss_flags_them_again(arr, session, instance):
    season_of_big_files(arr)
    service.run_scan(session, instance)
    service.dismiss_outlier(session, big(session)[0].id)
    service.undismiss_outliers(session, instance.id, [flags(session, dismissed=True)[0].id])
    assert len(big(session)) == 10


def test_dismissal_follows_the_file_not_the_slot(arr, session, instance):
    season_of_big_files(arr)
    service.run_scan(session, instance)
    target = big(session)[0]
    service.dismiss_outlier(session, target.id)
    replaced = next(f for f in arr.files if f.file_id == target.file_id)
    replaced.file_id, replaced.size_bytes = 999, int(200 * 100 * 1048576)
    service.run_scan(session, instance)
    assert any(o.file_id == 999 for o in flags(session))


def test_old_dismissals_are_tied_to_the_current_file(arr, session, instance):
    season_of_big_files(arr)
    service.run_scan(session, instance)
    old = big(session)[0]
    old.dismissed, old.file_id = True, None
    session.add(old)
    session.commit()
    service.run_scan(session, instance)
    assert flags(session, dismissed=True)[0].file_id is not None


def make_tier(arr, rate=50):
    for i in range(10):
        arr.add(rate + i * 0.2)


def test_auto_apply_under_threshold_and_queue_over_it(arr, session, instance):
    make_tier(arr)
    instance.auto_apply = True
    service.run_scan(session, instance)           # 400 -> ~55 is far over 10%
    assert arr.writes == [] and queue(session)[0].status == "pending"
    instance.review_threshold_value, instance.review_threshold_unit = 100000, "mbmin"
    service.run_scan(session, instance)
    assert len(arr.writes) == 1 and queue(session)[0].status == "auto_applied"


def test_minimum_difference_ignores_small_changes(arr, session, instance):
    make_tier(arr)
    instance.min_diff_value = 100000
    service.run_scan(session, instance)
    assert queue(session) == []


def test_reject_sticks_until_proposal_moves(arr, session, instance):
    make_tier(arr)
    service.run_scan(session, instance)
    service.reject_change(session, queue(session)[0].id)
    service.run_scan(session, instance)
    assert [q.status for q in queue(session)] == ["rejected"]
    for f in arr.files:
        f.size_bytes *= 2
    service.run_scan(session, instance)
    assert [q.status for q in queue(session)] == ["rejected", "pending"]


def test_approve_then_revert_restores_old_values_and_unlimited(arr, session, instance):
    make_tier(arr)
    arr.definition["maxSize"] = None
    service.run_scan(session, instance)
    item = queue(session)[0]
    assert service.approve_change(session, item.id) == ""
    assert service.approve_change(session, item.id) != ""
    assert service.revert_change(session, item.id) == ""
    assert arr.definition["maxSize"] is None and arr.definition["preferredSize"] == 395.0
    service.run_scan(session, instance)
    assert [q.status for q in queue(session)] == ["reverted"]


def test_approve_refuses_when_live_values_moved(arr, session, instance):
    make_tier(arr)
    service.run_scan(session, instance)
    arr.definition["maxSize"] = 123.0
    assert "live values changed" in service.approve_change(session, queue(session)[0].id)
    assert arr.writes == []


def test_ceiling_caps_max_and_preferred(arr, session, instance):
    make_tier(arr)
    session.add(TierCeiling(instance_id=instance.id, quality_id=7, max_size=40))
    session.commit()
    service.run_scan(session, instance)
    item = queue(session)[0]
    assert item.new_max == 40 and item.new_preferred <= 40 and item.new_min <= 40


def test_clamped_to_app_limit(arr, session, instance):
    make_tier(arr, rate=990)
    service.run_scan(session, instance)
    assert queue(session)[0].new_max == 1000


def test_sonarr_v5_is_never_scanned_or_written(arr, session, instance):
    make_tier(arr)
    service.run_scan(session, instance)
    arr.version = "5.0.0.2569"
    assert "not supported" in service.approve_change(session, queue(session)[0].id)
    assert service.run_scan(session, instance).startswith("skipped")
    assert instance.unsupported and arr.writes == []
    assert arr_client.is_supported("radarr", "5.1") and not arr_client.is_supported("sonarr", "?")


def test_overlapping_scan_is_refused(arr, session, instance):
    with service.instance_lock(instance.id):
        assert service.run_scan(session, instance) == "already running"


def test_delete_removes_everything(arr, session, instance):
    season_of_big_files(arr)
    service.run_scan(session, instance)
    session.add(QualityTierOverride(instance_id=instance.id, quality_id=7, buffer_pct=9))
    session.commit()
    service.delete_instance(session, instance.id)
    for model in (Instance, MediaItem, OutlierFlag, ChangeQueueItem, QualityTierOverride, CachedFile):
        assert session.exec(select(model)).all() == []


def test_schedule_survives_restart():
    now = datetime(2026, 1, 2, tzinfo=timezone.utc)
    inst = Instance(id=1, name="a", type="radarr", base_url="x", api_key="k",
                    created_at=datetime(2025, 1, 1), last_scan_at=datetime(2026, 1, 1, 12))
    assert scheduler.next_run_time(inst, now) == datetime(2026, 1, 2, 12, tzinfo=timezone.utc)
    inst.last_scan_at = datetime(2025, 12, 1)
    assert scheduler.next_run_time(inst, now) == now + timedelta(minutes=1)


def test_multi_episode_runtime_fallback(monkeypatch):
    payloads = {
        "/api/v3/series": [{"id": 1, "runtime": 22}],
        "/api/v3/episodefile": [{"id": 5, "size": 1000, "seasonNumber": 1, "quality": {"quality": {"id": 7}}}],
        "/api/v3/episode": [{"episodeFileId": 5, "episodeNumber": n} for n in (1, 2)],
    }

    class Response:
        def __init__(self, data): self.data = data
        def raise_for_status(self): pass
        def json(self): return self.data

    class Client:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def get(self, path, params=None): return Response(payloads[path])

    monkeypatch.setattr(arr_client, "_client", lambda i: Client())
    inst = Instance(name="a", type="sonarr", base_url="x", api_key="k")
    assert arr_client.get_files(inst)[0].runtime_minutes == 44


def test_every_page_renders_and_forms_are_protected(arr, session, instance):
    season_of_big_files(arr)
    service.run_scan(session, instance)
    client = TestClient(app)
    base = f"/instances/{instance.id}"
    for path in ["/instances", base, f"{base}/media", f"{base}/queue", f"{base}/outliers", f"{base}/history", "/health"]:
        assert client.get(path).status_code == 200, path
    url = f"{base}/outliers/bulk-undismiss"
    assert client.post(url, headers={"origin": "http://evil.example"}).status_code == 403
    assert client.post(url, headers={"origin": "null"}).status_code == 403
    assert client.post(url, headers={"sec-fetch-site": "cross-site"}).status_code == 403
    assert client.post(url, headers={"origin": "http://testserver"}).status_code == 200
    assert client.post(f"{base}/settings", data={"scan_interval_minutes": 0}).status_code == 400
    assert client.post(f"{base}/connection", data={"name": "x", "base_url": "http://other"}).status_code == 400
    arr.version = "5.0.0"
    assert "not supported yet" in client.get(base).text
    assert 'class="unsupported"' in client.get("/instances").text
    assert client.post("/queue/12345/approve").status_code == 404
