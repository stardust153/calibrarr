import logging
import threading
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.background import BackgroundScheduler
from sqlmodel import Session, select

from app import sync_service
from app.db import engine
from app.models import Instance

log = logging.getLogger("calibrarr.scheduler")
scheduler = BackgroundScheduler(timezone=timezone.utc)


def _job(instance_id: int):
    try:
        with Session(engine) as session:
            instance = session.get(Instance, instance_id)
            if not instance:
                return
            status = sync_service.run_scan(session, instance)
            log.info("Scan finished for instance %s: %s", instance.name, status)
    finally:
        # run_scan clears this itself; this covers a deleted instance.
        if not sync_service._locks[instance_id].locked():
            sync_service._scanning.discard(instance_id)


def run_now(instance_id: int):
    """Starts a manual scan in the background."""
    sync_service.mark_scanning(instance_id)
    threading.Thread(target=_job, args=[instance_id], daemon=True).start()


def next_run_time(instance: Instance, now: datetime) -> datetime:
    """One interval after the last scan (or creation), so restarting the
    container doesn't push the schedule back. Overdue scans run in a minute."""
    base = (instance.last_scan_at or instance.created_at).replace(tzinfo=timezone.utc)
    return max(base + timedelta(minutes=instance.scan_interval_minutes), now + timedelta(minutes=1))


def reschedule_instance(instance: Instance):
    scheduler.add_job(
        _job,
        "interval",
        minutes=instance.scan_interval_minutes,
        args=[instance.id],
        id=f"instance-{instance.id}",
        replace_existing=True,
        next_run_time=next_run_time(instance, datetime.now(timezone.utc)),
        coalesce=True,
        misfire_grace_time=None,
    )


def unschedule_instance(instance_id: int):
    job_id = f"instance-{instance_id}"
    if scheduler.get_job(job_id):
        scheduler.remove_job(job_id)


def start():
    if not scheduler.running:
        scheduler.start()
    with Session(engine) as session:
        for instance in session.exec(select(Instance)):
            reschedule_instance(instance)
