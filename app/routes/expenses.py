"""Expenses: per project or general, paid now or on a supplier's account."""
from __future__ import annotations

from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload, selectinload

from .. import methods
from ..auth import current_session
from ..db import get_db
from ..models import Category, Expense, ExpenseEdit, House, Project, Supplier, natural_key
from ..money import format_cents, parse_cents, plain_amount
from ..services import banking, deleting
from ..services.audit import audit, snapshot
from ..util import parse_date, to_int
from ..web import (
    consume_form_token,
    form_dict,
    get_or_404,
    redirect,
    render,
    safe_next,
    today_for,
    void_row,
)

router = APIRouter(dependencies=[Depends(current_session)])


def _options(db: Session, keep: Expense | None = None) -> dict:
    """Choices for the expense form. `keep` adds the edited expense's own choices back in,
    even when its project is done or its category or supplier is archived."""
    keep_project = keep.project_id if keep else None
    keep_category = keep.category_id if keep else None
    keep_supplier = keep.supplier_id if keep else None
    projects = db.scalars(
        select(Project)
        .where(or_(Project.status == "active", Project.id == keep_project))
        .order_by(Project.section, Project.name)
    ).all()
    multiple_ids = [p.id for p in projects if p.is_multiple]
    houses = db.scalars(select(House).where(House.project_id.in_(multiple_ids))).all()
    return {
        "projects": projects,
        "houses": sorted(houses, key=lambda house: natural_key(house.house_number)),
        "categories": db.scalars(
            select(Category)
            .where(or_(Category.archived == False, Category.id == keep_category))  # noqa: E712
            .order_by(Category.id)
        ).all(),
        "suppliers": db.scalars(
            select(Supplier)
            .where(or_(Supplier.archived == False, Supplier.id == keep_supplier))  # noqa: E712
            .order_by(Supplier.name)
        ).all(),
    }


def _parse(db: Session, f: dict[str, str], expense: Expense | None = None) -> tuple[dict, list[str]]:
    """Validate the expense form. Returns the column values and a list of problems.
    `expense` is the saved expense being changed, which may keep the way of paying it has."""
    errors: list[str] = []
    values: dict = {"description": f.get("description", "")[:200], "note": f.get("note", "")[:1000]}

    try:
        values["date"] = parse_date(f.get("date"))
        if values["date"] is None:
            errors.append("Enter the date.")
    except ValueError as exc:
        errors.append(str(exc))

    project = None
    if f.get("project_id"):
        project = db.get(Project, to_int(f["project_id"]) or 0)
        if project is None:
            errors.append("Choose a project from the list.")
    values["project_id"] = project.id if project else None

    values["house_id"] = None
    if f.get("house_id") and project is not None and project.is_multiple:
        house = db.get(House, to_int(f["house_id"]) or 0)
        if house is None or house.project_id != project.id:
            errors.append("That house is not part of the chosen project.")
        else:
            values["house_id"] = house.id

    category = db.get(Category, to_int(f.get("category_id")) or 0)
    if category is None:
        errors.append("Choose a category.")
    values["category_id"] = category.id if category else None

    supplier_id = None
    new_supplier = f.get("new_supplier", "")[:120]
    if new_supplier:
        match = db.scalar(select(Supplier).where(func.lower(Supplier.name) == new_supplier.lower()))
        supplier_id = match.id if match else None
    elif f.get("supplier_id"):
        supplier = db.get(Supplier, to_int(f["supplier_id"]) or 0)
        if supplier is None:
            errors.append("Choose a supplier from the list.")
        else:
            supplier_id = supplier.id
    values["supplier_id"] = supplier_id
    values["_new_supplier"] = new_supplier if new_supplier and supplier_id is None else ""

    try:
        cents = parse_cents(f.get("amount"))
        values["amount_cents"] = -cents if f.get("is_return") else cents
    except ValueError as exc:
        errors.append(str(exc))

    pay_status = f.get("pay_status", "paid")
    if pay_status not in ("paid", "on_account"):
        errors.append("Choose paid now or on account.")
    values["pay_status"] = pay_status
    if pay_status == "on_account":
        values["method"] = None
        if supplier_id is None and not values["_new_supplier"]:
            errors.append("An expense on account needs a supplier.")
    else:
        # An expense paid at once is money that left Cash or Digital (or went onto the
        # credit card), so it has to say which.
        was_paid = expense is not None and expense.pay_status == "paid"
        try:
            values["method"] = methods.read(
                f, methods.PAID_OUT, current=expense.method if was_paid else None, existing=was_paid
            )
        except ValueError:
            errors.append("Choose how it was paid: cash, e-transfer, cheque, direct deposit or which card.")
            values["method"] = None
    return values, errors


def _find_duplicate(db: Session, values: dict, exclude_id: int | None = None) -> Expense | None:
    """A live expense with the same date, amount and supplier."""
    query = select(Expense).where(
        Expense.voided_at.is_(None),
        Expense.date == values["date"],
        Expense.amount_cents == values["amount_cents"],
    )
    if values["supplier_id"] is None:
        query = query.where(Expense.supplier_id.is_(None))
    else:
        query = query.where(Expense.supplier_id == values["supplier_id"])
    if exclude_id is not None:
        query = query.where(Expense.id != exclude_id)
    return db.scalars(query.limit(1)).first()


def _apply(db: Session, request: Request, expense: Expense, values: dict) -> None:
    new_supplier = values.pop("_new_supplier")
    if new_supplier:
        supplier = Supplier(name=new_supplier)
        db.add(supplier)
        db.flush()
        audit(db, request, "create", supplier)
        values["supplier_id"] = supplier.id
    for key, value in values.items():
        setattr(expense, key, value)


def _form(request: Request, db: Session, *, expense, f, errors, duplicate=None, status_code=200):
    return render(
        request,
        "expense_form.html",
        status_code=status_code,
        nav="expenses",
        title="Edit expense" if expense else "Add expense",
        expense=expense,
        f=f,
        errors=errors,
        duplicate=duplicate,
        **_options(db, keep=expense),
    )


@router.get("/expenses")
def expense_list(request: Request, db: Session = Depends(get_db)):
    q = request.query_params
    query = select(Expense).options(
        joinedload(Expense.project),
        joinedload(Expense.house),
        joinedload(Expense.category),
        joinedload(Expense.supplier),
        selectinload(Expense.edits),
    )
    scope = q.get("scope", "")
    if scope == "general":
        query = query.where(Expense.project_id.is_(None))
    elif to_int(scope) is not None:
        query = query.where(Expense.project_id == to_int(scope))
    if to_int(q.get("category")) is not None:
        query = query.where(Expense.category_id == to_int(q.get("category")))
    if to_int(q.get("supplier")) is not None:
        query = query.where(Expense.supplier_id == to_int(q.get("supplier")))
    filter_error = None
    try:
        date_from, date_to = parse_date(q.get("from")), parse_date(q.get("to"))
    except ValueError as exc:
        date_from = date_to = None
        filter_error = str(exc)
    if date_from:
        query = query.where(Expense.date >= date_from)
    if date_to:
        query = query.where(Expense.date <= date_to)
    text = q.get("q", "").strip()
    if text:
        like = f"%{text}%"
        query = query.where(or_(Expense.description.ilike(like), Expense.note.ilike(like)))
    if not q.get("voided"):
        query = query.where(Expense.voided_at.is_(None))

    expenses = db.scalars(query.order_by(Expense.date.desc(), Expense.id.desc()).limit(500)).all()
    return render(
        request,
        "expenses_list.html",
        nav="expenses",
        title="Expenses",
        expenses=expenses,
        total=sum(e.amount_cents for e in expenses if not e.is_void),
        q=q,
        filter_error=filter_error,
        all_projects=db.scalars(select(Project).order_by(Project.section, Project.name)).all(),
        categories=db.scalars(select(Category).order_by(Category.id)).all(),
        suppliers=db.scalars(select(Supplier).order_by(Supplier.name)).all(),
    )


@router.get("/expenses/new")
def expense_new(request: Request, db: Session = Depends(get_db)):
    q = request.query_params
    f = {
        "date": q.get("date") or today_for(request).isoformat(),
        "project_id": q.get("project_id", ""),
        "category_id": q.get("category_id", ""),
        "supplier_id": q.get("supplier_id", ""),
        "pay_status": "paid",
        "next": safe_next(q.get("next"), ""),
    }
    return _form(request, db, expense=None, f=f, errors=[])


@router.post("/expenses")
def expense_create(request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)):
    values, errors = _parse(db, f)
    if errors:
        return _form(request, db, expense=None, f=f, errors=errors, status_code=400)
    if not f.get("confirm_duplicate"):
        duplicate = _find_duplicate(db, values)
        if duplicate is not None:
            return _form(request, db, expense=None, f=f, errors=[], duplicate=duplicate)

    project_id = values["project_id"]
    default_next = f"/project/{project_id}/expenses" if project_id else "/expenses?scope=general"
    back = safe_next(f.get("next"), default_next)
    if not consume_form_token(db, f.get("form_token")):
        return redirect(request, back, "That expense was already saved.")

    expense = Expense()
    _apply(db, request, expense, values)
    db.add(expense)
    audit(db, request, "create", expense)
    db.commit()
    # Paid in cash: it came out of cash in hand, and the owner is told if that is now below zero.
    warning = banking.cash_warning(db) if expense.method == "cash" and expense.amount_cents > 0 else ""

    if f.get("again"):
        params = {"date": expense.date.isoformat(), "project_id": project_id or ""}
        if f.get("next"):
            params["next"] = back
        return redirect(request, f"/expenses/new?{urlencode(params)}", "Expense saved. Add the next one." + warning)
    return redirect(request, back, "Expense saved." + warning)


@router.get("/expenses/{eid}/edit")
def expense_edit_form(eid: int, request: Request, db: Session = Depends(get_db)):
    expense = get_or_404(db, Expense, eid)
    if expense.is_void:
        return redirect(request, "/expenses", "A voided expense cannot be edited.", "error")
    f = {
        "date": expense.date.isoformat(),
        "project_id": str(expense.project_id or ""),
        "house_id": str(expense.house_id or ""),
        "category_id": str(expense.category_id),
        "supplier_id": str(expense.supplier_id or ""),
        "description": expense.description,
        "amount": plain_amount(abs(expense.amount_cents)),
        "is_return": "1" if expense.amount_cents < 0 else "",
        "pay_status": expense.pay_status,
        "method": expense.method or "",
        "note": expense.note,
        "next": safe_next(request.query_params.get("next"), ""),
    }
    return _form(request, db, expense=expense, f=f, errors=[])


@router.post("/expenses/{eid}")
def expense_update(
    eid: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    expense = get_or_404(db, Expense, eid)
    if expense.is_void:
        return redirect(request, "/expenses", "A voided expense cannot be edited.", "error")
    values, errors = _parse(db, f, expense)
    # A new amount needs a reason, which stays under the expense from then on.
    old_amount = expense.amount_cents
    amount_changed = not errors and values["amount_cents"] != old_amount
    reason = f.get("reason", "")[:300]
    if amount_changed and not reason:
        errors.append("Say why the amount is being changed. The reason is kept under the expense.")
    if errors:
        return _form(request, db, expense=expense, f=f, errors=errors, status_code=400)
    if not f.get("confirm_duplicate"):
        duplicate = _find_duplicate(db, values, exclude_id=eid)
        if duplicate is not None:
            return _form(request, db, expense=expense, f=f, errors=[], duplicate=duplicate)
    before = snapshot(expense)
    if amount_changed:
        db.add(
            ExpenseEdit(
                expense_id=expense.id,
                old_amount_cents=old_amount,
                new_amount_cents=values["amount_cents"],
                note=reason,
            )
        )
    _apply(db, request, expense, values)
    audit(db, request, "update", expense, before=before)
    db.commit()
    default_next = (
        f"/project/{expense.project_id}/expenses" if expense.project_id else "/expenses?scope=general"
    )
    warning = banking.cash_warning(db) if expense.method == "cash" and expense.amount_cents > 0 else ""
    return redirect(request, safe_next(f.get("next"), default_next), "Expense updated." + warning)


@router.post("/expenses/{eid}/void")
def expense_void(
    eid: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    expense = get_or_404(db, Expense, eid)
    default_next = (
        f"/project/{expense.project_id}/expenses" if expense.project_id else "/expenses?scope=general"
    )
    back = safe_next(f.get("next"), default_next)
    if expense.is_void:
        return redirect(request, back, "That expense is already void.", "error")
    if not f.get("reason"):
        return redirect(request, back, "Give a reason for voiding the expense.", "error")
    before = snapshot(expense)
    void_row(expense, f["reason"])
    audit(db, request, "void", expense, before=before)
    db.commit()
    return redirect(request, back, "Expense voided.")


@router.post("/expenses/{eid}/delete")
def expense_delete(
    eid: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    """Remove an expense for good. A line about it, with the reason, stays in the history."""
    expense = get_or_404(db, Expense, eid)
    default_next = (
        f"/project/{expense.project_id}/expenses" if expense.project_id else "/expenses?scope=general"
    )
    back = safe_next(f.get("next"), default_next)
    reason = f.get("reason", "")[:300]
    if not reason:
        return redirect(request, back, deleting.REASON_NEEDED, "error")
    amount = format_cents(expense.amount_cents)
    deleting.delete_entry(db, request, expense, reason)
    db.commit()
    return redirect(request, back, f"Expense of {amount} deleted. It is listed in the history.")
