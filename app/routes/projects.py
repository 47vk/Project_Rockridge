"""Projects: the Fences and Other projects sections, the project tabs, and client payments."""
from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload, selectinload

from .. import methods
from ..auth import current_session
from ..db import get_db
from ..models import (
    CustomerPayment,
    CustomerPaymentEdit,
    Expense,
    House,
    Project,
    WorkDay,
    natural_key,
)
from ..money import format_cents, parse_cents
from ..services import banking, deleting
from ..services.audit import audit, snapshot
from ..services.payments import RESULT_MESSAGE, change_payment, edit_form_values, edit_page
from ..services.totals import house_finance, project_totals
from ..util import parse_date, to_int
from ..web import (
    SECTIONS,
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


def split_house_numbers(text: str) -> list[str]:
    """'12, 14\\n16' -> ['12', '14', '16'], without blanks or repeats."""
    seen: set[str] = set()
    out: list[str] = []
    for part in re.split(r"[,;\n]+", text or ""):
        number = part.strip()[:40]
        if number and number.lower() not in seen:
            seen.add(number.lower())
            out.append(number)
    return out


def _check_section(section: str) -> None:
    if section not in SECTIONS:
        raise HTTPException(status_code=404)


def _common_fields(f: dict[str, str], errors: list[str]) -> dict:
    """Customer, price, dates and note: the fields every project shares."""
    values: dict = {
        "customer_name": f.get("customer_name", "")[:120],
        "customer_phone": f.get("customer_phone", "")[:40],
        "note": f.get("note", "")[:1000],
        "price_cents": None,
        "started_on": None,
        "finished_on": None,
    }
    if f.get("price"):
        try:
            values["price_cents"] = parse_cents(f["price"], allow_zero=True)
        except ValueError as exc:
            errors.append(f"Agreed price: {exc}")
    for key, label in (("started_on", "Start date"), ("finished_on", "Finish date")):
        try:
            values[key] = parse_date(f.get(key))
        except ValueError as exc:
            errors.append(f"{label}: {exc}")
    return values


# ---------- lists and creation ----------

@router.get("/projects/{section}")
def project_list(section: str, request: Request, db: Session = Depends(get_db)):
    _check_section(section)
    projects = db.scalars(
        select(Project)
        .where(Project.section == section)
        .options(joinedload(Project.houses))
        .order_by(Project.name)
    ).unique().all()
    return render(
        request,
        "projects_list.html",
        nav=section,
        title=SECTIONS[section],
        section=section,
        active=[p for p in projects if p.status == "active"],
        done=[p for p in projects if p.status == "done"],
        totals=project_totals(db),
    )


@router.get("/projects/{section}/new")
def project_new(section: str, request: Request):
    _check_section(section)
    return render(
        request,
        "project_new.html",
        nav=section,
        title=f"New project · {SECTIONS[section]}",
        section=section,
        f={"fence_type": "single"},
        errors=[],
    )


@router.post("/projects/{section}/new")
def project_create(
    section: str, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    _check_section(section)
    errors: list[str] = []
    fence_type = None
    house_numbers: list[str] = []

    if section == "fence":
        fence_type = f.get("fence_type")
        if fence_type == "single":
            name = f.get("house_name", "")
            if not name:
                errors.append("Enter the house number or address.")
        elif fence_type == "multiple":
            name = f.get("subdivision_name", "")
            if not name:
                errors.append("Enter the subdivision or street name.")
            house_numbers = split_house_numbers(f.get("house_numbers", ""))
            if not house_numbers:
                errors.append("Enter at least one house number.")
        else:
            name = ""
            errors.append("Choose single house or multiple houses.")
    else:
        name = f.get("project_name", "")
        if not name:
            errors.append("Enter the project name.")

    values = _common_fields(f, errors)
    if errors:
        return render(
            request,
            "project_new.html",
            status_code=400,
            nav=section,
            title=f"New project · {SECTIONS[section]}",
            section=section,
            f=f,
            errors=errors,
        )
    if not consume_form_token(db, f.get("form_token")):
        return redirect(request, f"/projects/{section}", "That project was already saved.")

    # With several houses the price typed here is the price of each house; the project
    # itself has none, and its total is the sum of its houses.
    house_price = None
    if fence_type == "multiple":
        house_price, values["price_cents"] = values["price_cents"], None

    project = Project(section=section, fence_type=fence_type, name=name[:120], **values)
    project.houses = [House(house_number=number, price_cents=house_price) for number in house_numbers]
    db.add(project)
    audit(db, request, "create", project)
    db.commit()
    return redirect(request, f"/project/{project.id}", "Project created.")


# ---------- the project tabs ----------

def _tab(request: Request, db: Session, pid: int, tab: str, **ctx):
    project = get_or_404(db, Project, pid)
    return render(
        request,
        f"project_{tab}.html",
        nav=project.section,
        title=project.name,
        p=project,
        t=project_totals(db)[pid],
        tab=tab,
        **ctx,
    )


def _live_expenses(db: Session, pid: int) -> list[Expense]:
    return db.scalars(
        select(Expense)
        .where(Expense.project_id == pid)
        .options(
            joinedload(Expense.category),
            joinedload(Expense.supplier),
            joinedload(Expense.house),
            selectinload(Expense.edits),
        )
        .order_by(Expense.date.desc(), Expense.id.desc())
    ).all()


def _by_category(expenses: list[Expense]) -> list[tuple[str, int]]:
    totals: dict[str, int] = {}
    for e in expenses:
        if not e.is_void:
            totals[e.category.name] = totals.get(e.category.name, 0) + e.amount_cents
    return sorted(totals.items(), key=lambda kv: -kv[1])


def _work_days(db: Session, pid: int) -> list[WorkDay]:
    return db.scalars(
        select(WorkDay)
        .where(WorkDay.project_id == pid)
        .options(joinedload(WorkDay.worker))
        .order_by(WorkDay.date.desc(), WorkDay.id.desc())
    ).all()


def _by_worker(work_days: list[WorkDay]) -> list[tuple[str, dict]]:
    totals: dict[str, dict] = {}
    for d in work_days:
        if d.status == "worked":
            row = totals.setdefault(d.worker.name, {"half_days": 0, "pay": 0})
            row["half_days"] += d.half_days
            row["pay"] += d.pay_cents
    return sorted(totals.items())


@router.get("/project/{pid}")
def project_overview(pid: int, request: Request, db: Session = Depends(get_db)):
    project = get_or_404(db, Project, pid)
    expenses = _live_expenses(db, pid)
    return _tab(
        request,
        db,
        pid,
        "overview",
        by_category=_by_category(expenses),
        by_worker=_by_worker(_work_days(db, pid)),
        hf=house_finance(db, project) if project.is_multiple else None,
    )


def _finance_page(
    request: Request, db: Session, project: Project, *, f: dict | None = None, errors: list[str] | None = None,
    f_house: int | None = None, status_code: int = 200,
):
    """The Finance tab. `f` and `errors` are for a payment that was refused: its form
    comes back with what was typed (`f_house`: in which house's row)."""
    pid = project.id
    if project.is_multiple:
        # Several houses: a table with one row per house, each with its own customer,
        # price and payments.
        return render(
            request,
            "project_finance_houses.html",
            status_code=status_code,
            nav=project.section,
            title=project.name,
            p=project,
            t=project_totals(db)[pid],
            tab="finance",
            hf=house_finance(db, project),
            f=f or {},
            f_house=f_house,
            errors=errors or [],
        )
    payments = db.scalars(
        select(CustomerPayment)
        .where(CustomerPayment.project_id == pid)
        .options(selectinload(CustomerPayment.edits))
        .order_by(CustomerPayment.date, CustomerPayment.id)
    ).all()
    # Oldest first to build the running total, then shown newest first.
    rows = []
    running = 0
    for payment in payments:
        if payment.voided_at is None:
            running += payment.amount_cents
        rows.append({"p": payment, "running": running})
    rows.reverse()
    return _tab(request, db, pid, "finance", rows=rows, f=f or {}, errors=errors or [], status_code=status_code)


@router.get("/project/{pid}/finance")
def project_finance(pid: int, request: Request, db: Session = Depends(get_db)):
    return _finance_page(request, db, get_or_404(db, Project, pid))


@router.get("/project/{pid}/expenses")
def project_expenses(pid: int, request: Request, db: Session = Depends(get_db)):
    expenses = _live_expenses(db, pid)
    return _tab(request, db, pid, "expenses", expenses=expenses, by_category=_by_category(expenses))


@router.get("/project/{pid}/labour")
def project_labour(pid: int, request: Request, db: Session = Depends(get_db)):
    work_days = _work_days(db, pid)
    return _tab(request, db, pid, "labour", work_days=work_days, by_worker=_by_worker(work_days))


# ---------- editing a project ----------

@router.get("/project/{pid}/edit")
def project_edit_form(pid: int, request: Request, db: Session = Depends(get_db)):
    project = get_or_404(db, Project, pid)
    return render(
        request,
        "project_edit.html",
        nav=project.section,
        title=f"Edit {project.name}",
        p=project,
        f=None,
        errors=[],
    )


@router.post("/project/{pid}/edit")
def project_edit(
    pid: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    project = get_or_404(db, Project, pid)
    errors: list[str] = []
    name = f.get("name", "")
    if not name:
        errors.append("Enter the project name.")
    values = _common_fields(f, errors)
    if errors:
        return render(
            request,
            "project_edit.html",
            status_code=400,
            nav=project.section,
            title=f"Edit {project.name}",
            p=project,
            f=f,
            errors=errors,
        )
    if project.is_multiple:
        values["price_cents"] = None  # prices are set house by house on the Finance tab
    before = snapshot(project)
    project.name = name[:120]
    for key, value in values.items():
        setattr(project, key, value)
    audit(db, request, "update", project, before=before)
    db.commit()
    return redirect(request, f"/project/{pid}", "Project updated.")


@router.post("/project/{pid}/price")
def project_price(
    pid: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    """Set or change the agreed price from the Finance tab."""
    project = get_or_404(db, Project, pid)
    back = f"/project/{pid}/finance"
    if project.is_multiple:
        return redirect(request, back, "Set the agreed price on each house.", "error")
    try:
        cents = parse_cents(f.get("price"), allow_zero=True)
    except ValueError as exc:
        return redirect(request, back, f"Agreed price: {exc}", "error")
    before = snapshot(project)
    project.price_cents = cents
    audit(db, request, "update", project, before=before)
    db.commit()
    return redirect(request, back, f"Agreed price set to {format_cents(cents)}.")


@router.post("/project/{pid}/status")
def project_status(
    pid: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    project = get_or_404(db, Project, pid)
    status = f.get("status")
    if status not in ("active", "done"):
        raise HTTPException(status_code=404)
    before = snapshot(project)
    project.status = status
    if status == "done" and project.finished_on is None:
        project.finished_on = today_for(request)
    audit(db, request, "update", project, before=before)
    db.commit()
    message = "Project marked done." if status == "done" else "Project reopened."
    return redirect(request, f"/project/{pid}", message)


@router.post("/project/{pid}/houses")
def house_add(
    pid: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    project = get_or_404(db, Project, pid)
    if not project.is_multiple:
        raise HTTPException(status_code=404)
    existing = {house.house_number.lower() for house in project.houses}
    added = 0
    for number in split_house_numbers(f.get("house_numbers", "")):
        if number.lower() not in existing:
            house = House(project_id=pid, house_number=number)
            db.add(house)
            audit(db, request, "create", house)
            existing.add(number.lower())
            added += 1
    db.commit()
    if not added:
        return redirect(request, f"/project/{pid}#houses", "No new house numbers to add.", "error")
    return redirect(request, f"/project/{pid}#houses", f"Added {added} house{'s' if added != 1 else ''}.")


# ---------- payments from the client ----------

def _finance_url(project_id: int, house_id: int | None = None) -> str:
    """The Finance tab, scrolled to the house's row when the payment belongs to one."""
    url = f"/project/{project_id}/finance"
    return f"{url}#house-{house_id}" if house_id else url


def _save_payment(
    db: Session, request: Request, project: Project, f: dict[str, str], house: House | None = None
) -> CustomerPayment:
    """Validate and store a client payment. Raises ValueError with a readable message."""
    day, cents, method, note = parse_payment(f, methods.FROM_CLIENT, today_for(request))
    payment = CustomerPayment(
        project_id=project.id,
        house_id=house.id if house else None,
        date=day,
        amount_cents=cents,
        method=method,
        note=note,
    )
    db.add(payment)
    audit(db, request, "create", payment)
    return payment


@router.post("/project/{pid}/payments")
def customer_payment_add(
    pid: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    project = get_or_404(db, Project, pid)
    back = _finance_url(pid)
    if project.is_multiple:
        return redirect(request, back, "Add the payment on the house it is for.", "error")
    if not consume_form_token(db, f.get("form_token")):
        return redirect(request, back, "That payment was already saved.")
    try:
        payment = _save_payment(db, request, project, f)
    except ValueError as exc:
        db.rollback()
        # Nothing was saved. The page comes back with the form as it was typed.
        return _finance_page(request, db, project, f=f, errors=[str(exc)], status_code=400)
    db.commit()
    return redirect(
        request, back,
        f"Payment of {format_cents(payment.amount_cents)} recorded." + banking.not_counted_note(db, payment.date),
    )


# ---------- house by house, for a multiple-house project ----------

@router.post("/houses/{hid}/payments")
def house_payment_add(
    hid: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    """A payment from one house's customer, added from that house's row."""
    house = get_or_404(db, House, hid)
    back = _finance_url(house.project_id, hid)
    if not consume_form_token(db, f.get("form_token")):
        return redirect(request, back, "That payment was already saved.")
    try:
        payment = _save_payment(db, request, house.project, f, house)
    except ValueError as exc:
        db.rollback()
        # Nothing was saved. The page comes back with that house's row as it was typed.
        return _finance_page(
            request, db, house.project, f=f, errors=[f"House {house.house_number}: {exc}"], f_house=hid,
            status_code=400,
        )
    db.commit()
    return redirect(
        request,
        back,
        f"Payment of {format_cents(payment.amount_cents)} recorded for house {house.house_number}."
        + banking.not_counted_note(db, payment.date),
    )


@router.post("/houses/{hid}")
def house_update(
    hid: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    """The customer and agreed price of one house."""
    house = get_or_404(db, House, hid)
    back = _finance_url(house.project_id, hid)
    price = None
    if f.get("price"):
        try:
            price = parse_cents(f["price"], allow_zero=True)
        except ValueError as exc:
            return redirect(request, back, f"House {house.house_number}, agreed price: {exc}", "error")
    before = snapshot(house)
    house.customer_name = f.get("customer_name", "")[:120]
    house.customer_phone = f.get("customer_phone", "")[:40]
    house.price_cents = price
    audit(db, request, "update", house, before=before)
    db.commit()
    return redirect(request, back, f"House {house.house_number} saved.")


@router.post("/project/{pid}/house-prices")
def house_prices_set(
    pid: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    """Give every house in the project the same agreed price."""
    project = get_or_404(db, Project, pid)
    if not project.is_multiple:
        raise HTTPException(status_code=404)
    back = _finance_url(pid)
    try:
        cents = parse_cents(f.get("price"), allow_zero=True)
    except ValueError as exc:
        return redirect(request, back, f"Agreed price: {exc}", "error")
    for house in project.houses:
        before = snapshot(house)
        house.price_cents = cents
        audit(db, request, "update", house, before=before)
    db.commit()
    count = len(project.houses)
    return redirect(
        request, back, f"Agreed price set to {format_cents(cents)} for all {count} house{'s' if count != 1 else ''}."
    )


@router.post("/customer-payments/{payment_id}/house")
def customer_payment_assign(
    payment_id: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    """Give a payment saved before the project was split by house to one of its houses."""
    payment = get_or_404(db, CustomerPayment, payment_id)
    house = db.get(House, to_int(f.get("house_id")) or 0)
    if payment.house_id is not None or house is None or house.project_id != payment.project_id:
        return redirect(
            request, _finance_url(payment.project_id), "Choose one of this project's houses.", "error"
        )
    before = snapshot(payment)
    payment.house_id = house.id
    audit(db, request, "update", payment, before=before)
    db.commit()
    return redirect(
        request, _finance_url(payment.project_id, house.id), f"Payment moved to house {house.house_number}."
    )


# ---------- a client payment from Home, choosing the project ----------

def _payment_form(request: Request, db: Session, f: dict, errors: list[str], status_code: int = 200):
    projects = db.scalars(select(Project).order_by(Project.status, Project.section, Project.name)).all()
    houses = db.scalars(
        select(House).join(Project).where(Project.fence_type == "multiple")
    ).all()
    return render(
        request,
        "payment_new.html",
        status_code=status_code,
        nav="home",
        title="Add client payment",
        projects=projects,
        houses=sorted(houses, key=lambda house: natural_key(house.house_number)),
        totals=project_totals(db),
        f=f,
        errors=errors,
    )


@router.get("/payments/new")
def payment_new(request: Request, db: Session = Depends(get_db)):
    """Record a client payment from anywhere, choosing the project on the form."""
    f = {
        "project_id": request.query_params.get("project_id", ""),
        "date": today_for(request).isoformat(),
    }
    return _payment_form(request, db, f, [])


@router.post("/payments")
def payment_create(request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)):
    project = db.get(Project, to_int(f.get("project_id")) or 0)
    if project is None:
        return _payment_form(request, db, f, ["Choose the project this payment is for."], 400)
    house = None
    if project.is_multiple:
        house = db.get(House, to_int(f.get("house_id")) or 0)
        if house is None or house.project_id != project.id:
            return _payment_form(request, db, f, ["Choose the house this payment is for."], 400)
    back = _finance_url(project.id, house.id if house else None)
    if not consume_form_token(db, f.get("form_token")):
        return redirect(request, back, "That payment was already saved.")
    try:
        payment = _save_payment(db, request, project, f, house)
    except ValueError as exc:
        db.rollback()
        return _payment_form(request, db, f, [str(exc)], 400)
    db.commit()
    where = f"{project.name}, house {house.house_number}" if house else project.name
    return redirect(
        request, back,
        f"Payment of {format_cents(payment.amount_cents)} recorded for {where}."
        + banking.not_counted_note(db, payment.date),
    )


# ---------- changing, noting and voiding a saved client payment ----------

def _payment_edit_page(request: Request, payment: CustomerPayment, f: dict, errors: list[str], status_code: int = 200):
    project, house = payment.project, payment.house
    where = f"{project.name}, house {house.house_number}" if house else project.name
    return edit_page(
        request,
        payment,
        f,
        errors,
        status_code=status_code,
        nav=project.section,
        action=f"/customer-payments/{payment.id}/edit",
        back=_finance_url(project.id, payment.house_id),
        crumb=f"{where} / Finance",
        subject=f"for {where}",
        amount_label="Amount received",
        offered=methods.FROM_CLIENT,
    )


@router.get("/customer-payments/{payment_id}/edit")
def customer_payment_edit_form(payment_id: int, request: Request, db: Session = Depends(get_db)):
    payment = get_or_404(db, CustomerPayment, payment_id)
    if payment.voided_at is not None:
        return redirect(
            request,
            _finance_url(payment.project_id, payment.house_id),
            "A voided payment cannot be changed.",
            "error",
        )
    return _payment_edit_page(request, payment, edit_form_values(payment), [])


@router.post("/customer-payments/{payment_id}/edit")
def customer_payment_edit(
    payment_id: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    """Change a saved client payment. A new amount, date or method needs a reason."""
    payment = get_or_404(db, CustomerPayment, payment_id)
    back = _finance_url(payment.project_id, payment.house_id)
    if payment.voided_at is not None:
        return redirect(request, back, "A voided payment cannot be changed.", "error")
    before = snapshot(payment)
    cash_before = banking.cash_in_hand(db)
    try:
        result = change_payment(db, payment, CustomerPaymentEdit, f, methods.FROM_CLIENT, today_for(request))
    except ValueError as exc:
        return _payment_edit_page(request, payment, f, [str(exc)], 400)
    if result != "same":
        audit(db, request, "update", payment, before=before)
        db.commit()
    # Lowering a client's cash payment, or marking it as paid another way, takes cash out of cash in hand.
    after = banking.not_counted_note(db, payment.date) + banking.cash_warning(db, cash_before) if result == "changed" else ""
    return redirect(request, back, RESULT_MESSAGE[result] + after)


@router.post("/customer-payments/{payment_id}/note")
def customer_payment_note(
    payment_id: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    payment = get_or_404(db, CustomerPayment, payment_id)
    before = snapshot(payment)
    payment.note = f.get("note", "")[:500]
    audit(db, request, "update", payment, before=before)
    db.commit()
    return redirect(request, _finance_url(payment.project_id, payment.house_id), "Note saved.")


@router.post("/customer-payments/{payment_id}/void")
def customer_payment_void(
    payment_id: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    payment = get_or_404(db, CustomerPayment, payment_id)
    back = _finance_url(payment.project_id, payment.house_id)
    if payment.voided_at is not None:
        return redirect(request, back, "That payment is already void.", "error")
    if not f.get("reason"):
        return redirect(request, back, "Give a reason for voiding the payment.", "error")
    before = snapshot(payment)
    cash_before = banking.cash_in_hand(db)
    void_row(payment, f["reason"])
    audit(db, request, "void", payment, before=before)
    db.commit()
    # A client's cash payment that no longer counts is cash that is no longer in hand.
    return redirect(request, back, "Payment voided." + banking.cash_warning(db, cash_before))


@router.post("/customer-payments/{payment_id}/delete")
def customer_payment_delete(
    payment_id: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    """Remove a client's payment for good. A line about it, with the reason, stays in the history."""
    payment = get_or_404(db, CustomerPayment, payment_id)
    back = _finance_url(payment.project_id, payment.house_id)
    reason = f.get("reason", "")[:300]
    if not reason:
        return redirect(request, back, deleting.REASON_NEEDED, "error")
    amount = format_cents(payment.amount_cents)
    cash_before = banking.cash_in_hand(db)
    deleting.delete_entry(db, request, payment, reason)
    db.commit()
    return redirect(
        request, back,
        f"Payment of {amount} deleted. It is listed in the history." + banking.cash_warning(db, cash_before),
    )
