"""Labour schedule: plan the week, then confirm each day as full, half or absent."""
from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, joinedload

from ..auth import current_session
from ..db import get_db
from ..models import Project, WorkDay, Worker
from ..money import format_cents
from ..services import deleting, paydays
from ..services.audit import audit, snapshot
from ..services.schedule import ScheduleError, confirm_planned, copy_week, plan_day, set_day
from ..util import monday_of, parse_date, to_int
from ..web import form_dict, get_or_404, redirect, render, safe_next, today_for

router = APIRouter(dependencies=[Depends(current_session)])

MAX_PLAN_DAYS = 31


def _week_url(day) -> str:
    return f"/schedule?week={monday_of(day).isoformat()}"


def _project_choice(db: Session, raw: str | None) -> int | None:
    """'general' -> None (no project); otherwise the id of an existing project."""
    if raw in (None, "", "general"):
        return None
    project = db.get(Project, to_int(raw) or 0)
    if project is None:
        raise ScheduleError("Choose a project from the list.")
    return project.id


@router.get("/schedule")
def week_view(request: Request, db: Session = Depends(get_db)):
    day = today_for(request)
    try:
        chosen = parse_date(request.query_params.get("week")) or day
    except ValueError:
        chosen = day
    monday = monday_of(chosen)
    days = [monday + timedelta(days=i) for i in range(7)]

    entries = db.scalars(
        select(WorkDay)
        .where(WorkDay.date >= monday, WorkDay.date <= days[-1])
        .options(joinedload(WorkDay.worker), joinedload(WorkDay.project))
        .order_by(WorkDay.id)
    ).all()
    cells: dict[tuple, list[WorkDay]] = {}
    used: dict[tuple, int] = {}
    for entry in entries:
        key = (entry.worker_id, entry.date)
        cells.setdefault(key, []).append(entry)
        if entry.status in ("planned", "worked"):
            used[key] = used.get(key, 0) + entry.half_days

    with_entries = {entry.worker_id for entry in entries}
    workers = db.scalars(
        select(Worker)
        .where(or_(Worker.active == True, Worker.id.in_(with_entries)))  # noqa: E712
        .order_by(Worker.name)
    ).all()
    projects = db.scalars(
        select(Project).where(Project.status == "active").order_by(Project.section, Project.name)
    ).all()

    return render(
        request,
        "schedule.html",
        nav="schedule",
        title="Schedule",
        monday=monday,
        days=days,
        prev_week=monday - timedelta(days=7),
        next_week=monday + timedelta(days=7),
        this_week=monday_of(day),
        workers=workers,
        projects=projects,
        cells=cells,
        used=used,
        # Days with a payment against them: undoing one says what happens to that money.
        paid_ids=paydays.with_money(db, [e.id for e in entries if e.status == "worked"]),
        week_pay=sum(e.pay_cents for e in entries if e.status == "worked"),
        week_days=sum(e.half_days for e in entries if e.status == "worked") / 2,
        to_confirm=sum(1 for e in entries if e.status == "planned" and e.date <= day),
    )


@router.post("/schedule/plan")
def plan_range(request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)):
    """Assign one worker to a project for a run of days."""
    back = safe_next(f.get("next"), "/schedule")
    worker = db.get(Worker, to_int(f.get("worker_id")) or 0)
    if worker is None:
        return redirect(request, back, "Choose a worker.", "error")
    try:
        start = parse_date(f.get("date_from"))
        end = parse_date(f.get("date_to")) or start
        project_id = _project_choice(db, f.get("project_id"))
    except (ValueError, ScheduleError) as exc:
        return redirect(request, back, str(exc), "error")
    if start is None:
        return redirect(request, back, "Enter the first day.", "error")
    if end < start:
        return redirect(request, back, "The last day is before the first day.", "error")
    if (end - start).days >= MAX_PLAN_DAYS:
        return redirect(request, back, f"Plan at most {MAX_PLAN_DAYS} days at a time.", "error")

    planned = skipped = 0
    day = start
    while day <= end:
        if day.weekday() < 5 or f.get("weekends"):
            try:
                audit(db, request, "create", plan_day(db, worker, project_id, day))
                planned += 1
            except ScheduleError:
                skipped += 1
        day += timedelta(days=1)
    db.commit()

    message = f"Planned {planned} day{'s' if planned != 1 else ''} for {worker.name}."
    if skipped:
        message += f" Skipped {skipped} already full."
    return redirect(request, _week_url(start), message, "ok" if planned else "error")


@router.post("/schedule/cell")
def plan_cell(request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)):
    """Assign from a single cell of the weekly grid."""
    worker = db.get(Worker, to_int(f.get("worker_id")) or 0)
    try:
        day = parse_date(f.get("date"))
    except ValueError:
        day = None
    if worker is None or day is None:
        raise HTTPException(status_code=404)
    try:
        entry = plan_day(db, worker, _project_choice(db, f.get("project_id")), day)
    except ScheduleError as exc:
        return redirect(request, _week_url(day), str(exc), "error")
    audit(db, request, "create", entry)
    db.commit()
    return redirect(request, _week_url(day))


@router.post("/schedule/day/{day_id}")
def change_day(
    day_id: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    """Confirm a day as full or half, mark it absent, undo that, or remove a planned day."""
    entry = get_or_404(db, WorkDay, day_id)
    back = safe_next(f.get("next"), _week_url(entry.date))
    action = f.get("action")
    is_future = entry.date > today_for(request)
    before = snapshot(entry)

    if action in ("remove", "delete"):
        # A day that was only planned, or marked absent, carries no pay and goes at once.
        # A confirmed day is pay owed to someone, so deleting it needs a reason.
        reason = f.get("reason", "")[:300]
        confirmed = entry.status == "worked"
        if confirmed and not reason:
            return redirect(
                request, back,
                "A confirmed day is pay owed, so deleting it needs a reason. Delete it from the worker's page.",
                "error",
            )
        # Money a payment put against the day is let go with it. It stays paid to the worker.
        paid = paydays.against_day(db, entry.id) if confirmed else 0
        deleting.delete_entry(
            db, request, entry, reason, also=f"was marked paid ({format_cents(paid)})" if paid else ""
        )
        db.commit()
        message = "Confirmed day deleted. It is listed in the history." if confirmed else None
        if paid:
            message += f" The {format_cents(paid)} that paid it stays recorded as paid, and is not against any day now."
        return redirect(request, back, message)

    try:
        if action in ("full", "half"):
            # A day that has not happened yet can be planned as half or full, not confirmed.
            set_day(db, entry, "planned" if is_future else "worked", 2 if action == "full" else 1)
        elif action == "absent" and not is_future:
            set_day(db, entry, "absent", entry.half_days)
        elif action == "undo":
            set_day(db, entry, "planned", entry.half_days)
        else:
            raise HTTPException(status_code=404)
    except ScheduleError as exc:
        db.rollback()
        return redirect(request, back, str(exc), "error")
    audit(db, request, "update", entry, before=before)
    db.commit()
    return redirect(request, back)


@router.post("/schedule/copy")
def copy_last_week(request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)):
    try:
        monday = monday_of(parse_date(f.get("week")) or today_for(request))
    except ValueError:
        raise HTTPException(status_code=404) from None
    created = copy_week(db, monday - timedelta(days=7), monday)
    audit(db, request, "copy_week", entity="work_days")
    db.commit()
    if not created:
        return redirect(request, _week_url(monday), "Nothing to copy from last week.", "error")
    return redirect(request, _week_url(monday), f"Copied {created} day{'s' if created != 1 else ''} from last week.")


@router.post("/schedule/confirm")
def confirm_week(request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)):
    try:
        monday = monday_of(parse_date(f.get("week")) or today_for(request))
    except ValueError:
        raise HTTPException(status_code=404) from None
    count = confirm_planned(db, monday, today_for(request))
    audit(db, request, "confirm_week", entity="work_days")
    db.commit()
    if not count:
        return redirect(request, _week_url(monday), "No planned days to confirm.", "error")
    return redirect(request, _week_url(monday), f"Confirmed {count} day{'s' if count != 1 else ''} as worked.")
