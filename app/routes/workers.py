"""Workers: day rates, days worked, payments and the balance owed."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload, selectinload

from ..auth import current_session
from ..db import get_db
from ..models import WorkDay, Worker, WorkerPayment, WorkerPaymentEdit
from ..money import format_cents, parse_cents
from ..services import deleting
from ..services.audit import audit, snapshot
from ..services.payments import RESULT_MESSAGE, change_payment, edit_form_values, edit_page
from ..services.totals import worker_balances
from ..web import (
    consume_form_token,
    form_dict,
    get_or_404,
    parse_payment,
    redirect,
    render,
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


@router.get("/workers/{wid}")
def worker_detail(wid: int, request: Request, db: Session = Depends(get_db)):
    worker = get_or_404(db, Worker, wid)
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
    return render(
        request,
        "worker_detail.html",
        nav="workers",
        title=worker.name,
        w=worker,
        b=worker_balances(db)[wid],
        days=days,
        payments=payments,
    )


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
    get_or_404(db, Worker, wid)
    back = f"/workers/{wid}"
    try:
        day, cents, method, note = parse_payment(f)
    except ValueError as exc:
        return redirect(request, back, str(exc), "error")
    if not consume_form_token(db, f.get("form_token")):
        return redirect(request, back, "That payment was already saved.")
    payment = WorkerPayment(worker_id=wid, date=day, amount_cents=cents, method=method, note=note)
    db.add(payment)
    audit(db, request, "create", payment)
    db.commit()
    return redirect(request, back, "Payment to worker recorded.")


def _payment_edit_page(request: Request, payment: WorkerPayment, f: dict, errors: list[str], status_code: int = 200):
    worker = payment.worker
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
    )


@router.get("/worker-payments/{payment_id}/edit")
def worker_payment_edit_form(payment_id: int, request: Request, db: Session = Depends(get_db)):
    payment = get_or_404(db, WorkerPayment, payment_id)
    if payment.voided_at is not None:
        return redirect(request, f"/workers/{payment.worker_id}", "A voided payment cannot be changed.", "error")
    return _payment_edit_page(request, payment, edit_form_values(payment), [])


@router.post("/worker-payments/{payment_id}/edit")
def worker_payment_edit(
    payment_id: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    """Change a saved payment to a worker. A new amount, date or method needs a reason."""
    payment = get_or_404(db, WorkerPayment, payment_id)
    back = f"/workers/{payment.worker_id}"
    if payment.voided_at is not None:
        return redirect(request, back, "A voided payment cannot be changed.", "error")
    before = snapshot(payment)
    try:
        result = change_payment(db, payment, WorkerPaymentEdit, f)
    except ValueError as exc:
        return _payment_edit_page(request, payment, f, [str(exc)], 400)
    if result != "same":
        audit(db, request, "update", payment, before=before)
        db.commit()
    return redirect(request, back, RESULT_MESSAGE[result])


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
    void_row(payment, f["reason"])
    audit(db, request, "void", payment, before=before)
    db.commit()
    return redirect(request, back, "Payment voided.")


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
    deleting.delete_entry(db, request, payment, reason)
    db.commit()
    return redirect(request, back, f"Payment of {amount} deleted. It is listed in the history.")
