"""Workers: day rates, days worked, payments and the balance owed."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload, selectinload

from .. import methods
from ..auth import current_session
from ..db import get_db
from ..models import WorkDay, Worker, WorkerPayment, WorkerPaymentEdit
from ..money import format_cents, parse_cents
from ..services import banking, deleting, paydays
from ..services.audit import audit, snapshot
from ..services.payments import RESULT_MESSAGE, change_payment, edit_form_values, edit_page
from ..services.totals import worker_balances
from ..util import parse_date
from ..web import (
    consume_form_token,
    form_dict,
    get_or_404,
    parse_payment,
    redirect,
    render,
    today_for,
    void_row,
)

router = APIRouter(dependencies=[Depends(current_session)])


def _name_taken(db: Session, name: str, exclude_id: int | None = None) -> bool:
    query = select(Worker.id).where(func.lower(Worker.name) == name.lower())
    if exclude_id is not None:
        query = query.where(Worker.id != exclude_id)
    return db.scalar(query) is not None


@router.get("/workers")
def worker_list(request: Request, db: Session = Depends(get_db)):
    workers = db.scalars(select(Worker).order_by(Worker.active.desc(), Worker.name)).all()
    balances = worker_balances(db)
    return render(
        request,
        "workers.html",
        nav="workers",
        title="Workers",
        workers=workers,
        balances=balances,
        total_owed=sum(max(b["balance"], 0) for b in balances.values()),
    )


@router.post("/workers")
def worker_create(request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)):
    name = f.get("name", "")[:120]
    if not name:
        return redirect(request, "/workers", "Enter the worker's name.", "error")
    if _name_taken(db, name):
        return redirect(request, "/workers", f"{name} is already a worker.", "error")
    try:
        rate = parse_cents(f.get("day_rate"), allow_zero=True)
    except ValueError as exc:
        return redirect(request, "/workers", f"Day rate: {exc}", "error")
    worker = Worker(name=name, phone=f.get("phone", "")[:40], day_rate_cents=rate)
    db.add(worker)
    audit(db, request, "create", worker)
    db.commit()
    return redirect(request, "/workers", f"{name} added.")


def _worker_page(
    request: Request, db: Session, worker: Worker, *, f: dict | None = None, errors: list[str] | None = None,
    status_code: int = 200,
):
    """A worker's page. `month` (2026-12) picks the month the calendar shows, and `day`
    (2026-12-15) the date whose details are listed under it. `f` and `errors` are for a
    payment that was refused: its form comes back with what was typed and ticked."""
    wid = worker.id
    today = today_for(request)
    try:
        chosen = parse_date(request.query_params.get("day"))
    except ValueError:
        chosen = None
    month = request.query_params.get("month")
    # A date on its own opens the month it is in.
    first = paydays.parse_month(month, today) if month or chosen is None else chosen.replace(day=1)
    against = paydays.covered(db, wid)
    used = paydays.used(db, wid)
    covers = paydays.days_by_payment(db, wid)
    days = db.scalars(
        select(WorkDay)
        .where(WorkDay.worker_id == wid, WorkDay.status != "planned")
        .options(joinedload(WorkDay.project))
        .order_by(WorkDay.date.desc(), WorkDay.id.desc())
        .limit(200)
    ).all()
    payments = db.scalars(
        select(WorkerPayment)
        .where(WorkerPayment.worker_id == wid)
        .options(selectinload(WorkerPayment.edits))
        .order_by(WorkerPayment.date.desc(), WorkerPayment.id.desc())
        .limit(200)
    ).all()
    open_days = paydays.open_days(db, wid)
    if f is not None:  # the form came back with a mistake in it: keep what was ticked
        for entry in open_days:
            entry["ticked"] = bool(f.get(f"day_{entry['day'].id}"))
    return render(
        request,
        "worker_detail.html",
        status_code=status_code,
        nav="workers",
        title=worker.name,
        w=worker,
        b=worker_balances(db)[wid],
        days=days,
        payments=payments,
        cal=paydays.month_view(db, wid, first, today, chosen),
        chosen=chosen,
        detail=paydays.day_detail(db, wid, chosen) if chosen else [],
        against=against,
        # Under each payment: the days it is for, and what of it is not against a day.
        pay_info={
            p.id: {
                "days": paydays.span_text(covers.get(p.id, [])),
                "left": 0 if p.voided_at else p.amount_cents - used.get(p.id, 0),
            }
            for p in payments
        },
        open_days=open_days,
        loose=paydays.loose_cents(db, wid),
        f=f,
        errors=errors or [],
    )


@router.get("/workers/{wid}")
def worker_detail(wid: int, request: Request, db: Session = Depends(get_db)):
    return _worker_page(request, db, get_or_404(db, Worker, wid))


@router.post("/workers/{wid}")
def worker_update(
    wid: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    worker = get_or_404(db, Worker, wid)
    back = f"/workers/{wid}"
    name = f.get("name", "")[:120]
    if not name:
        return redirect(request, back, "Enter the worker's name.", "error")
    if _name_taken(db, name, exclude_id=wid):
        return redirect(request, back, f"{name} is already a worker.", "error")
    try:
        rate = parse_cents(f.get("day_rate"), allow_zero=True)
    except ValueError as exc:
        return redirect(request, back, f"Day rate: {exc}", "error")
    before = snapshot(worker)
    worker.name = name
    worker.phone = f.get("phone", "")[:40]
    worker.day_rate_cents = rate
    worker.active = bool(f.get("active"))
    audit(db, request, "update", worker, before=before)
    db.commit()
    return redirect(request, back, "Worker updated. Days already confirmed keep their old rate.")


@router.post("/workers/{wid}/payments")
def worker_payment_add(
    wid: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    worker = get_or_404(db, Worker, wid)
    back = f"/workers/{wid}"
    cash_before = banking.cash_in_hand(db)
    try:
        day, cents, method, note = parse_payment(f, methods.TO_WORKER, today_for(request))
    except ValueError as exc:
        # Nothing was saved. The page comes back with the form as it was typed and ticked.
        return _worker_page(request, db, worker, f=f, errors=[str(exc)], status_code=400)
    if not consume_form_token(db, f.get("form_token")):
        return redirect(request, back, "That payment was already saved.")
    payment = WorkerPayment(worker_id=wid, date=day, amount_cents=cents, method=method, note=note)
    db.add(payment)
    # The days ticked on the form are what this payment is for.
    ticked = paydays.ticked_ids(f)
    outcome = paydays.cover(db, payment, ticked)
    audit(db, request, "create", payment)
    db.commit()
    if ticked:
        more = outcome.text()
    elif paydays.open_days(db, wid):
        more = "No days were ticked, so no day is marked paid by it."
    else:
        more = ""
    after = banking.not_counted_note(db, day) + banking.cash_warning(db, cash_before)
    return redirect(request, back + "#payments", f"Payment to worker recorded. {more}".strip() + after)


@router.post("/workers/{wid}/cover-oldest")
def worker_cover_oldest(wid: int, request: Request, db: Session = Depends(get_db)):
    """Put money already paid, and not against any day, onto the oldest days still
    waiting. No payment is added or changed: this only says what the money was for."""
    worker = get_or_404(db, Worker, wid)
    back = f"/workers/{wid}#payments"
    outcome = paydays.spread(db, wid)
    if not outcome.full and not outcome.part:
        return redirect(request, back, "There was nothing to put against a day.", "error")
    audit(db, request, "cover_days", entity="workers", entity_id=wid)
    db.commit()
    text = outcome.text().replace(" of this payment is not against", " is still not against")
    return redirect(request, back, f"Money already paid to {worker.name} was put against the oldest days. {text}")


def _payment_edit_page(
    request: Request, db: Session, payment: WorkerPayment, f: dict, errors: list[str], status_code: int = 200
):
    worker = payment.worker
    days = paydays.open_days(db, worker.id, payment)
    if "days_shown" in f:  # the form came back with a mistake in it: keep what was ticked
        for entry in days:
            entry["ticked"] = bool(f.get(f"day_{entry['day'].id}"))
    return edit_page(
        request,
        payment,
        f,
        errors,
        status_code=status_code,
        nav="workers",
        action=f"/worker-payments/{payment.id}/edit",
        back=f"/workers/{worker.id}",
        crumb=worker.name,
        subject=f"to {worker.name}",
        amount_label="Amount paid",
        offered=methods.TO_WORKER,
        days=days,
        who=worker.name,
        loose=sum(left for _p, left in paydays.loose(db, worker.id, skip_id=payment.id)),
    )


@router.get("/worker-payments/{payment_id}/edit")
def worker_payment_edit_form(payment_id: int, request: Request, db: Session = Depends(get_db)):
    payment = get_or_404(db, WorkerPayment, payment_id)
    if payment.voided_at is not None:
        return redirect(request, f"/workers/{payment.worker_id}", "A voided payment cannot be changed.", "error")
    return _payment_edit_page(request, db, payment, edit_form_values(payment), [])


@router.post("/worker-payments/{payment_id}/edit")
def worker_payment_edit(
    payment_id: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    """Change a saved payment to a worker. A new amount, date or method needs a reason.
    Changing only the days it is for needs none: no money changes."""
    payment = get_or_404(db, WorkerPayment, payment_id)
    back = f"/workers/{payment.worker_id}"
    if payment.voided_at is not None:
        return redirect(request, back, "A voided payment cannot be changed.", "error")
    before = snapshot(payment)
    cash_before = banking.cash_in_hand(db)
    days_before = [(day.id, cents) for day, cents in paydays.days_of(db, payment)]
    try:
        result = change_payment(db, payment, WorkerPaymentEdit, f, methods.TO_WORKER, today_for(request))
    except ValueError as exc:
        db.rollback()
        return _payment_edit_page(request, db, payment, f, [str(exc)], 400)
    more = ""
    if "days_shown" in f:
        # The page listed the days, so what is ticked is what the payment is for.
        ticked = paydays.ticked_ids(f)
        outcome = paydays.cover(db, payment, ticked)
        more = outcome.text() if ticked else "It is not against any day now."
    elif paydays.fit(db, payment):
        more = "It no longer covers every day it was against: the latest of them are payment pending again."
    days_changed = [(day.id, cents) for day, cents in paydays.days_of(db, payment)] != days_before
    if result == "same" and not days_changed:
        db.rollback()
        return redirect(request, back, RESULT_MESSAGE["same"])
    audit(db, request, "update", payment, before=before)
    db.commit()
    first = RESULT_MESSAGE[result] if result != "same" else "The days this payment is for were changed."
    after = banking.not_counted_note(db, payment.date) + banking.cash_warning(db, cash_before) if result == "changed" else ""
    return redirect(request, back + "#payments", f"{first} {more if days_changed else ''}".strip() + after)


@router.post("/worker-payments/{payment_id}/void")
def worker_payment_void(
    payment_id: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    payment = get_or_404(db, WorkerPayment, payment_id)
    back = f"/workers/{payment.worker_id}"
    if payment.voided_at is not None:
        return redirect(request, back, "That payment is already void.", "error")
    if not f.get("reason"):
        return redirect(request, back, "Give a reason for voiding the payment.", "error")
    before = snapshot(payment)
    # A void payment no longer counts, so the days it paid are waiting for payment again.
    freed = paydays.release_payment(db, payment)
    void_row(payment, f["reason"])
    audit(db, request, "void", payment, before=before)
    db.commit()
    more = f" The days it paid ({paydays.span_text(freed)}) are payment pending again." if freed else ""
    return redirect(request, back, "Payment voided." + more)


@router.post("/worker-payments/{payment_id}/delete")
def worker_payment_delete(
    payment_id: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    """Remove a payment to a worker for good. A line about it stays in the history."""
    payment = get_or_404(db, WorkerPayment, payment_id)
    back = f"/workers/{payment.worker_id}"
    reason = f.get("reason", "")[:300]
    if not reason:
        return redirect(request, back, deleting.REASON_NEEDED, "error")
    amount = format_cents(payment.amount_cents)
    freed = [day.date for day, _cents in paydays.days_of(db, payment)]
    # The money against its days goes with the payment, so those days wait for payment again.
    deleting.delete_entry(db, request, payment, reason, also=f"was for {paydays.span_text(freed)}" if freed else "")
    db.commit()
    more = f" The days it paid ({paydays.span_text(freed)}) are payment pending again." if freed else ""
    return redirect(request, back, f"Payment of {amount} deleted. It is listed in the history.{more}")
