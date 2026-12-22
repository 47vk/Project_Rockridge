"""Labour schedule rules: planning days, confirming them, and what a day pays."""
from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import Project, WorkDay, Worker
from ..money import day_pay
from . import paydays


class ScheduleError(Exception):
    """A scheduling rule was broken; the message is shown to the user."""


def used_half_days(db: Session, worker_id: int, day: date, exclude_id: int | None = None) -> int:
    """Half-days already planned or worked by this worker on this date."""
    query = select(func.coalesce(func.sum(WorkDay.half_days), 0)).where(
        WorkDay.worker_id == worker_id,
        WorkDay.date == day,
        WorkDay.status.in_(("planned", "worked")),
    )
    if exclude_id is not None:
        query = query.where(WorkDay.id != exclude_id)
    return int(db.scalar(query))


def plan_day(db: Session, worker: Worker, project_id: int | None, day: date) -> WorkDay:
    """Plan a worker onto a project for a day: a full day, or the free half if one is taken."""
    used = used_half_days(db, worker.id, day)
    if used >= 2:
        raise ScheduleError(f"{worker.name} already has a full day on {day:%a %b} {day.day}.")
    entry = WorkDay(
        worker_id=worker.id, project_id=project_id, date=day, status="planned", half_days=2 - used
    )
    db.add(entry)
    db.flush()
    return entry


def set_day(db: Session, entry: WorkDay, status: str, half_days: int) -> None:
    """Change a day's status and length, storing the rate and pay when it is confirmed."""
    if status in ("planned", "worked"):
        used = used_half_days(db, entry.worker_id, entry.date, exclude_id=entry.id)
        if used + half_days > 2:
            raise ScheduleError(
                f"{entry.worker.name} has another entry that day, so this one can only be a half day."
            )
    # Work out the rate and pay first, then change the row in one go: the database
    # refuses a 'worked' day without pay, even for an instant.
    rate = pay = None
    if status == "worked":
        rate = entry.rate_cents if entry.rate_cents is not None else entry.worker.day_rate_cents
        pay = day_pay(rate, half_days)
    entry.status = status
    entry.half_days = half_days
    entry.rate_cents = rate
    entry.pay_cents = pay
    db.flush()
    # A day that was marked paid and is no longer a worked day, or pays less than it
    # did, lets go of the money against it. The money stays paid to the worker.
    paydays.after_day_change(db, entry)


def copy_week(db: Session, from_monday: date, to_monday: date) -> int:
    """Repeat one week's plan in another week. Returns how many days were planned."""
    source = db.scalars(
        select(WorkDay)
        .join(Worker)
        .where(
            WorkDay.date >= from_monday,
            WorkDay.date < from_monday + timedelta(days=7),
            WorkDay.status.in_(("planned", "worked")),
            Worker.active == True,  # noqa: E712
        )
        .order_by(WorkDay.id)
    ).all()
    done_projects = set(db.scalars(select(Project.id).where(Project.status == "done")))
    created = 0
    for old in source:
        if old.project_id in done_projects:
            continue
        day = to_monday + (old.date - from_monday)
        used = used_half_days(db, old.worker_id, day)
        if used + old.half_days > 2:
            continue
        db.add(
            WorkDay(
                worker_id=old.worker_id,
                project_id=old.project_id,
                date=day,
                status="planned",
                half_days=old.half_days,
            )
        )
        db.flush()
        created += 1
    return created


def confirm_planned(db: Session, monday: date, up_to: date) -> int:
    """Confirm every planned day in the week, up to and including `up_to`, as worked."""
    entries = db.scalars(
        select(WorkDay).where(
            WorkDay.date >= monday,
            WorkDay.date < monday + timedelta(days=7),
            WorkDay.date <= up_to,
            WorkDay.status == "planned",
        )
    ).all()
    for entry in entries:
        set_day(db, entry, "worked", entry.half_days)
    return len(entries)
