"""Suppliers: purchases on account and the payments made against them."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload, selectinload

from .. import methods
from ..auth import current_session
from ..db import get_db
from ..models import Expense, Supplier, SupplierPayment, SupplierPaymentEdit
from ..money import format_cents
from ..services import banking, deleting
from ..services.audit import audit, snapshot
from ..services.payments import RESULT_MESSAGE, change_payment, edit_form_values, edit_page
from ..services.totals import supplier_balances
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
    query = select(Supplier.id).where(func.lower(Supplier.name) == name.lower())
    if exclude_id is not None:
        query = query.where(Supplier.id != exclude_id)
    return db.scalar(query) is not None


@router.get("/suppliers")
def supplier_list(request: Request, db: Session = Depends(get_db)):
    suppliers = db.scalars(select(Supplier).order_by(Supplier.archived, Supplier.name)).all()
    balances = supplier_balances(db)
    return render(
        request,
        "suppliers.html",
        nav="suppliers",
        title="Suppliers",
        suppliers=suppliers,
        balances=balances,
        total_owed=sum(max(b["balance"], 0) for b in balances.values()),
    )


@router.post("/suppliers")
def supplier_create(request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)):
    name = f.get("name", "")[:120]
    if not name:
        return redirect(request, "/suppliers", "Enter the supplier's name.", "error")
    if _name_taken(db, name):
        return redirect(request, "/suppliers", f"{name} is already a supplier.", "error")
    supplier = Supplier(name=name, phone=f.get("phone", "")[:40], note=f.get("note", "")[:500])
    db.add(supplier)
    audit(db, request, "create", supplier)
    db.commit()
    return redirect(request, "/suppliers", f"{name} added.")


def _supplier_page(
    request: Request, db: Session, supplier: Supplier, *, f: dict | None = None, errors: list[str] | None = None,
    status_code: int = 200,
):
    """A supplier's page. `f` and `errors` are for a payment that was refused: its form
    comes back with what was typed."""
    sid = supplier.id
    q = request.query_params
    filter_error = None
    try:
        date_from, date_to = parse_date(q.get("from")), parse_date(q.get("to"))
    except ValueError as exc:
        date_from = date_to = None
        filter_error = str(exc)

    purchases_q = (
        select(Expense)
        .where(Expense.supplier_id == sid)
        .options(joinedload(Expense.project), joinedload(Expense.category))
    )
    payments_q = (
        select(SupplierPayment)
        .where(SupplierPayment.supplier_id == sid)
        .options(selectinload(SupplierPayment.edits))
    )
    if date_from:
        purchases_q = purchases_q.where(Expense.date >= date_from)
        payments_q = payments_q.where(SupplierPayment.date >= date_from)
    if date_to:
        purchases_q = purchases_q.where(Expense.date <= date_to)
        payments_q = payments_q.where(SupplierPayment.date <= date_to)
    purchases = db.scalars(purchases_q.order_by(Expense.date.desc(), Expense.id.desc())).all()
    payments = db.scalars(
        payments_q.order_by(SupplierPayment.date.desc(), SupplierPayment.id.desc())
    ).all()

    return render(
        request,
        "supplier_detail.html",
        status_code=status_code,
        nav="suppliers",
        title=supplier.name,
        s=supplier,
        b=supplier_balances(db)[sid],
        purchases=purchases,
        payments=payments,
        range_on_account=sum(
            e.amount_cents for e in purchases if not e.is_void and e.pay_status == "on_account"
        ),
        range_paid=sum(p.amount_cents for p in payments if p.voided_at is None),
        q=q,
        filter_error=filter_error,
        f=f,
        errors=errors or [],
    )


@router.get("/suppliers/{sid}")
def supplier_detail(sid: int, request: Request, db: Session = Depends(get_db)):
    return _supplier_page(request, db, get_or_404(db, Supplier, sid))


@router.post("/suppliers/{sid}")
def supplier_update(
    sid: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    supplier = get_or_404(db, Supplier, sid)
    name = f.get("name", "")[:120]
    if not name:
        return redirect(request, f"/suppliers/{sid}", "Enter the supplier's name.", "error")
    if _name_taken(db, name, exclude_id=sid):
        return redirect(request, f"/suppliers/{sid}", f"{name} is already a supplier.", "error")
    before = snapshot(supplier)
    supplier.name = name
    supplier.phone = f.get("phone", "")[:40]
    supplier.note = f.get("note", "")[:500]
    supplier.archived = bool(f.get("archived"))
    audit(db, request, "update", supplier, before=before)
    db.commit()
    return redirect(request, f"/suppliers/{sid}", "Supplier updated.")


@router.post("/suppliers/{sid}/payments")
def supplier_payment_add(
    sid: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    supplier = get_or_404(db, Supplier, sid)
    back = f"/suppliers/{sid}"
    cash_before = banking.cash_in_hand(db)
    try:
        day, cents, method, note = parse_payment(f, methods.PAID_OUT, today_for(request))
    except ValueError as exc:
        # Nothing was saved. The page comes back with the form as it was typed.
        return _supplier_page(request, db, supplier, f=f, errors=[str(exc)], status_code=400)
    if not consume_form_token(db, f.get("form_token")):
        return redirect(request, back, "That payment was already saved.")
    payment = SupplierPayment(supplier_id=sid, date=day, amount_cents=cents, method=method, note=note)
    db.add(payment)
    audit(db, request, "create", payment)
    db.commit()
    after = banking.not_counted_note(db, day) + banking.cash_warning(db, cash_before)
    return redirect(request, back, "Payment to supplier recorded." + after)


def _payment_edit_page(request: Request, payment: SupplierPayment, f: dict, errors: list[str], status_code: int = 200):
    supplier = payment.supplier
    return edit_page(
        request,
        payment,
        f,
        errors,
        status_code=status_code,
        nav="suppliers",
        action=f"/supplier-payments/{payment.id}/edit",
        back=f"/suppliers/{supplier.id}",
        crumb=supplier.name,
        subject=f"to {supplier.name}",
        amount_label="Amount paid",
        offered=methods.PAID_OUT,
    )


@router.get("/supplier-payments/{payment_id}/edit")
def supplier_payment_edit_form(payment_id: int, request: Request, db: Session = Depends(get_db)):
    payment = get_or_404(db, SupplierPayment, payment_id)
    if payment.voided_at is not None:
        return redirect(
            request, f"/suppliers/{payment.supplier_id}", "A voided payment cannot be changed.", "error"
        )
    return _payment_edit_page(request, payment, edit_form_values(payment), [])


@router.post("/supplier-payments/{payment_id}/edit")
def supplier_payment_edit(
    payment_id: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    """Change a saved payment to a supplier. A new amount, date or method needs a reason."""
    payment = get_or_404(db, SupplierPayment, payment_id)
    back = f"/suppliers/{payment.supplier_id}"
    if payment.voided_at is not None:
        return redirect(request, back, "A voided payment cannot be changed.", "error")
    before = snapshot(payment)
    cash_before = banking.cash_in_hand(db)
    try:
        result = change_payment(db, payment, SupplierPaymentEdit, f, methods.PAID_OUT, today_for(request))
    except ValueError as exc:
        return _payment_edit_page(request, payment, f, [str(exc)], 400)
    if result != "same":
        audit(db, request, "update", payment, before=before)
        db.commit()
    after = banking.not_counted_note(db, payment.date) + banking.cash_warning(db, cash_before) if result == "changed" else ""
    return redirect(request, back, RESULT_MESSAGE[result] + after)


@router.post("/supplier-payments/{payment_id}/void")
def supplier_payment_void(
    payment_id: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    payment = get_or_404(db, SupplierPayment, payment_id)
    back = f"/suppliers/{payment.supplier_id}"
    if payment.voided_at is not None:
        return redirect(request, back, "That payment is already void.", "error")
    if not f.get("reason"):
        return redirect(request, back, "Give a reason for voiding the payment.", "error")
    before = snapshot(payment)
    void_row(payment, f["reason"])
    audit(db, request, "void", payment, before=before)
    db.commit()
    return redirect(request, back, "Payment voided.")


@router.post("/supplier-payments/{payment_id}/delete")
def supplier_payment_delete(
    payment_id: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    """Remove a payment to a supplier for good. A line about it stays in the history."""
    payment = get_or_404(db, SupplierPayment, payment_id)
    back = f"/suppliers/{payment.supplier_id}"
    reason = f.get("reason", "")[:300]
    if not reason:
        return redirect(request, back, deleting.REASON_NEEDED, "error")
    amount = format_cents(payment.amount_cents)
    deleting.delete_entry(db, request, payment, reason)
    db.commit()
    return redirect(request, back, f"Payment of {amount} deleted. It is listed in the history.")
