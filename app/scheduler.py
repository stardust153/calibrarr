import logging

from apscheduler.schedulers.background import BackgroundScheduler
from sqlmodel import Session, select

from app.db import engine
from app.models import Instance
from app.sync_service import run_scan

log = logging.getLogger("calibrarr.scheduler")
scheduler = BackgroundScheduler()


def _job(instance_id: int):
    with Session(engine) as session:
        instance = session.get(Instance, instance_id)
        if not instance:
            return
        status = run_scan(session, instance)
        log.info("Scan finished for instance %s: %s", instance.name, status)


def reschedule_instance(instance: Instance):
    job_id = f"instance-{instance.id}"
    if scheduler.get_job(job_id):
        scheduler.remove_job(job_id)
    scheduler.add_job(
        _job,
        "interval",
        minutes=instance.scan_interval_minutes,
        args=[instance.id],
        id=job_id,
        replace_existing=True,
        # Deliberately NOT passing next_run_time=None here — that tells
        # APScheduler to skip computing a next run time entirely, leaving the
        # job permanently unscheduled (this was the actual bug: periodic scans
        # never fired at all). Leaving it unset lets APScheduler compute the
        # normal "now + interval" first run.
    )


def unschedule_instance(instance_id: int):
    job_id = f"instance-{instance_id}"
    if scheduler.get_job(job_id):
        scheduler.remove_job(job_id)


def start():
    with Session(engine) as session:
        for instance in session.exec(select(Instance)):
            reschedule_instance(instance)
    if not scheduler.running:
        scheduler.start()
