"""Deleting, and the history that is kept of it.

Voiding leaves an entry on screen, crossed out. Deleting removes it: it is gone from
every list and every total. What stays is one line in the history saying what it was,
when it went, from which device and, for anything with money in it, why.

Every delete goes through this module, and always in the same order:

  1. the history line is written (with the entry's details copied into it, because
     afterwards there is nothing left to look them up from);
  2. the entry is removed.

The database enforces that order for money entries: it refuses to delete an expense, a
payment or a confirmed work day that the history does not already record (see db.py).

ONE RULE GOVERNS DELETING A PROJECT, HOUSE, WORKER OR SUPPLIER:

    it never removes, and never changes, money that involves someone else.

A day a worker was confirmed as having worked is pay he is owed whatever happens to the
project. A purchase on a supplier's account is still owed to the supplier. Money a
client paid was really received. None of that may disappear as a side effect of
deleting the thing it was filed under. So each such entry is either

  * KEPT and re-filed where it still counts (a deleted project's expenses and confirmed
    days move to General; a deleted house's payments wait to be given to another house), or
  * a reason the delete is REFUSED until those entries are dealt with one by one
    (each of those deletes is deliberate, asks for a reason and says what it changes).

What does go with it is only what cannot matter to anyone's money: houses, days that
were merely planned, and entries already voided.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date

from fastapi import Request
from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from ..models import (
    AuditLog,
    BankEntry,
    BankEntryEdit,
    Category,
    CustomerPayment,
    CustomerPaymentEdit,
    Expense,
    ExpenseEdit,
    House,
    Invoice,
    Project,
    Quote,
    Supplier,
    SupplierPayment,
    SupplierPaymentEdit,
    WorkDay,
    Worker,
    WorkerPayment,
    WorkerPaymentEdit,
)
from ..money import format_cents
from ..web import METHOD_LABELS, SECTIONS
from . import banking
from .audit import audit, snapshot

# What each kind of entry is called on the History page.
KINDS = {
    "expenses": "Expense",
    "customer_payments": "Payment from client",
    "worker_payments": "Payment to worker",
    "supplier_payments": "Payment to supplier",
    "bank_entries": "Banking entry",
    "work_days": "Work day",
    "projects": "Project",
    "houses": "House",
    "workers": "Worker",
    "suppliers": "Supplier",
    "quotes": "Quote",
    "invoices": "Invoice",
    "categories": "Expense category",
    "quote_categories": "Quote category",
    "quote_template_items": "Quote item",
    "quote_logo": "Quote logo",
}

# The record of changes kept under an entry goes with it: (table of changes, its link).
_CHANGES = {
    Expense: (ExpenseEdit, ExpenseEdit.expense_id),
    CustomerPayment: (CustomerPaymentEdit, CustomerPaymentEdit.payment_id),
    WorkerPayment: (WorkerPaymentEdit, WorkerPaymentEdit.payment_id),
    SupplierPayment: (SupplierPaymentEdit, SupplierPaymentEdit.payment_id),
    BankEntry: (BankEntryEdit, BankEntryEdit.payment_id),
}

REASON_NEEDED = "Say why it is being deleted. The reason is kept in the history."


def _day(value: date) -> str:
    return f"{value:%b} {value.day}, {value.year}"


def _job(project: Project | None, house: House | None = None) -> str:
    if project is None:
        return "General"
    return f"{project.name}, house {house.house_number}" if house is not None else project.name


def describe(obj) -> str:
    """One line saying what an entry is, written while everything it names still exists."""
    parts: list[str]
    if isinstance(obj, Expense):
        # How it was paid says which Banking balance goes back when it is deleted.
        parts = [
            _day(obj.date), format_cents(obj.amount_cents), obj.category.name,
            obj.supplier.name if obj.supplier else "", _job(obj.project, obj.house), obj.description,
            "on account" if obj.pay_status == "on_account" else METHOD_LABELS.get(obj.method or "", ""),
            "was void" if obj.is_void else "",
        ]
    elif isinstance(obj, CustomerPayment):
        parts = [
            _day(obj.date), f"{format_cents(obj.amount_cents)} from client", _job(obj.project, obj.house),
            METHOD_LABELS.get(obj.method or "", ""), obj.note, "was void" if obj.voided_at else "",
        ]
    elif isinstance(obj, WorkerPayment):
        parts = [
            _day(obj.date), f"{format_cents(obj.amount_cents)} to {obj.worker.name}",
            METHOD_LABELS.get(obj.method or "", ""), obj.note, "was void" if obj.voided_at else "",
        ]
    elif isinstance(obj, SupplierPayment):
        parts = [
            _day(obj.date), f"{format_cents(obj.amount_cents)} to {obj.supplier.name}",
            METHOD_LABELS.get(obj.method or "", ""), obj.note, "was void" if obj.voided_at else "",
        ]
    elif isinstance(obj, BankEntry):
        parts = [
            _day(obj.date), banking.entry_summary(obj), METHOD_LABELS.get(obj.method or "", ""), obj.note,
            "was void" if obj.voided_at else "",
        ]
    elif isinstance(obj, WorkDay):
        length = "half day" if obj.half_days == 1 else "full day"
        parts = [
            _day(obj.date), obj.worker.name, f"{length}, {obj.status}",
            f"pay {format_cents(obj.pay_cents)}" if obj.status == "worked" else "", _job(obj.project),
        ]
    elif isinstance(obj, Project):
        section = SECTIONS.get(obj.section, obj.section)
        kind = obj.kind_label.lower()
        parts = [
            obj.name, section if kind in ("", "project") else f"{section}, {kind}", obj.customer_name,
            f"agreed {format_cents(obj.price_cents)}" if obj.price_cents is not None else "",
        ]
    elif isinstance(obj, House):
        parts = [
            f"House {obj.house_number} of {obj.project.name}", obj.customer_name,
            f"agreed {format_cents(obj.price_cents)}" if obj.price_cents is not None else "",
        ]
    elif isinstance(obj, Worker):
        parts = [obj.name, f"day rate {format_cents(obj.day_rate_cents)}"]
    elif isinstance(obj, Quote):
        parts = [f"Quote #{obj.number}", _day(obj.date), obj.address, obj.city, f"total {format_cents(obj.total_cents)}"]
    elif isinstance(obj, Invoice):
        parts = [
            f"Invoice #{obj.number}", _day(obj.date), obj.customer_name, obj.address, obj.city,
            f"total {format_cents(obj.total_cents)}",
            f"marked paid {_day(obj.paid_on)}" if obj.paid_on else "not marked paid",
            f"from quote #{obj.quote_number}" if obj.quote_number else "",
        ]
    else:
        parts = [str(getattr(obj, "name", "") or getattr(obj, "description", "") or "")]
    return " · ".join(part for part in parts if part)


def record(db: Session, request: Request | None, obj, *, reason: str = "", part_of: str = "", also: str = "") -> None:
    """Write the history line for an entry that is about to be deleted. `also` adds to
    what the line says, such as what was kept when the thing it was filed under went."""
    audit(
        db, request, "delete", entity=obj.__tablename__, entity_id=obj.id, before=snapshot(obj),
        summary=" · ".join(part for part in (describe(obj), also) if part), reason=reason, part_of=part_of,
    )


def _remove(db: Session, model, ids: list[int]) -> None:
    """Remove rows whose history lines are already written, and the changes kept under them."""
    db.flush()  # the history lines reach the database before anything is deleted
    for start in range(0, len(ids), 400):
        chunk = ids[start:start + 400]
        if model in _CHANGES:
            changes, link = _CHANGES[model]
            db.execute(delete(changes).where(link.in_(chunk)))
        db.execute(delete(model).where(model.id.in_(chunk)))


def delete_entry(db: Session, request: Request | None, obj, reason: str = "", also: str = "") -> None:
    """Delete one expense, payment, work day, quote, invoice or category, leaving its
    history line. `also` adds to what that line says, such as the days a payment was for."""
    record(db, request, obj, reason=reason, also=also)
    if isinstance(obj, (Quote, Invoice)):
        db.flush()
        db.delete(obj)  # its sections and lines go with it
    else:
        _remove(db, type(obj), [obj.id])
    db.flush()
    db.expire_all()


# ---------- a project, house, worker or supplier ----------

@dataclass
class Group:
    """Entries of one kind under the thing being deleted."""

    name: str  # "confirmed work days"
    one: str  # "confirmed work day"
    rows: list
    cents: int | None = None  # the money in them, when that means something
    note: str = ""  # for entries that are kept: where they go, and why

    @property
    def count(self) -> int:
        return len(self.rows)

    @property
    def phrase(self) -> str:
        return f"{self.count} {self.one if self.count == 1 else self.name}"


@dataclass
class Plan:
    """What deleting something would do. Worked out fresh each time it is needed."""

    blocked: list[Group] = field(default_factory=list)  # money entries that stop it
    advice: list[str] = field(default_factory=list)  # what to do instead, when blocked
    kept: list[Group] = field(default_factory=list)  # re-filed, never deleted
    deleted: list[Group] = field(default_factory=list)  # goes with it

    @property
    def allowed(self) -> bool:
        return not self.blocked


def label(obj) -> str:
    """'Project Maple Grove', 'Worker Sam Ortiz': how the thing is named in the history."""
    if isinstance(obj, House):
        return f"House {obj.house_number} of {obj.project.name}"
    return f"{KINDS[obj.__tablename__]} {obj.name}"


def confirm_name(obj) -> str:
    """What has to be typed to confirm deleting it."""
    return obj.house_number if isinstance(obj, House) else obj.name


def _live(rows: list) -> tuple[list, list]:
    """Split entries into those that count and those already voided."""
    return [r for r in rows if r.voided_at is None], [r for r in rows if r.voided_at is not None]


def _group(found: list[Group], name: str, one: str, rows: list, cents: int | None = None, note: str = "") -> None:
    if rows:
        found.append(Group(name, one, rows, cents, note))


def plan_for(db: Session, obj) -> Plan:
    """Work out what deleting a project, house, worker or supplier would do."""
    def rows(model, condition):
        return list(db.scalars(select(model).where(condition).order_by(model.id)))

    plan = Plan()
    if isinstance(obj, Project):
        paid, void_paid = _live(rows(CustomerPayment, CustomerPayment.project_id == obj.id))
        days = rows(WorkDay, WorkDay.project_id == obj.id)
        worked = [d for d in days if d.status == "worked"]
        expenses = rows(Expense, Expense.project_id == obj.id)
        # Money a client really paid has nowhere else to be filed, so it stops the delete.
        _group(plan.blocked, "payments from the client", "payment from the client", paid, sum(p.amount_cents for p in paid))
        if plan.blocked:
            plan.advice = [
                "If the job is finished or was cancelled, mark it Done instead. It leaves the lists of active "
                "work and keeps every record.",
                "If those payments were entered by mistake, delete them on the Finance tab first. Each one asks "
                "for a reason. Then come back and delete the project.",
            ]
        _group(plan.kept, "confirmed work days", "confirmed work day", worked, sum(d.pay_cents or 0 for d in worked),
               "Moved to General. The workers earned this pay, so what they are owed does not change.")
        _group(plan.kept, "expenses", "expense", expenses, sum(e.amount_cents for e in expenses if not e.is_void),
               "Moved to General. The money was spent, and anything bought on a supplier's account is still owed.")
        # In the order they have to be removed: a voided payment can point at a house.
        _group(plan.deleted, "voided payments from the client", "voided payment from the client", void_paid)
        _group(plan.deleted, "planned or absent work days", "planned or absent work day",
               [d for d in days if d.status != "worked"])
        _group(plan.deleted, "houses", "house", rows(House, House.project_id == obj.id))

    elif isinstance(obj, House):
        payments = rows(CustomerPayment, CustomerPayment.house_id == obj.id)
        expenses = rows(Expense, Expense.house_id == obj.id)
        _group(plan.kept, "payments from the client", "payment from the client", payments,
               sum(p.amount_cents for p in payments if p.voided_at is None),
               'Moved to "Payments not yet given to a house" on the Finance tab, to be given to the right house.')
        _group(plan.kept, "expenses", "expense", expenses, sum(e.amount_cents for e in expenses if not e.is_void),
               "Moved to All houses of this project.")

    elif isinstance(obj, Worker):
        days = rows(WorkDay, WorkDay.worker_id == obj.id)
        worked = [d for d in days if d.status == "worked"]
        paid, void_paid = _live(rows(WorkerPayment, WorkerPayment.worker_id == obj.id))
        _group(plan.blocked, "confirmed work days", "confirmed work day", worked, sum(d.pay_cents or 0 for d in worked))
        _group(plan.blocked, "payments to this worker", "payment to this worker", paid, sum(p.amount_cents for p in paid))
        if plan.blocked:
            plan.advice = [
                f"To stop offering {obj.name} on the schedule, untick Active on their page. Everything is kept.",
                "If those days or payments were entered by mistake, delete them one by one on their page first. "
                "Each one asks for a reason.",
            ]
        _group(plan.deleted, "planned or absent work days", "planned or absent work day",
               [d for d in days if d.status != "worked"])
        _group(plan.deleted, "voided payments", "voided payment", void_paid)

    elif isinstance(obj, Supplier):
        bought, void_bought = [], []
        for expense in rows(Expense, Expense.supplier_id == obj.id):
            (void_bought if expense.is_void else bought).append(expense)
        paid, void_paid = _live(rows(SupplierPayment, SupplierPayment.supplier_id == obj.id))
        _group(plan.blocked, "expenses bought from this supplier", "expense bought from this supplier", bought,
               sum(e.amount_cents for e in bought))
        _group(plan.blocked, "payments to this supplier", "payment to this supplier", paid, sum(p.amount_cents for p in paid))
        if plan.blocked:
            plan.advice = [
                f"To stop offering {obj.name} on new expenses, tick Archived on its page. Everything is kept.",
                "If an expense was put under the wrong supplier, edit the expense and choose the right one. "
                "If an entry was made by mistake, delete it first; it asks for a reason.",
            ]
        _group(plan.deleted, "voided expenses", "voided expense", void_bought)
        _group(plan.deleted, "voided payments", "voided payment", void_paid)
    else:
        raise TypeError(f"{type(obj).__name__} is not deleted this way")
    return plan


def _refile(db: Session, request: Request | None, obj, plan: Plan) -> None:
    """Move the entries that are kept to where they still count, before `obj` goes."""
    today = _day(date.today())
    for group in plan.kept:
        for row in group.rows:
            before = snapshot(row)
            if isinstance(obj, Project):
                row.project_id = None
                if isinstance(row, Expense):
                    row.house_id = None
                    # So the General list still says where the expense came from: in the
                    # description, which every list and export shows, and in full in the note.
                    origin = f" (was under {obj.name})"
                    row.description = (row.description[: 200 - len(origin)] + origin).strip()
                    row.note = f"{row.note} Was under {obj.name}, a project deleted {today}.".strip()[:1000]
            else:  # a house: its payments wait for another house, its expenses stay with the project
                row.house_id = None
            audit(db, request, "update", row, before=before)
    db.flush()


def delete_with_plan(db: Session, request: Request | None, obj, reason: str = "") -> Plan:
    """Delete a project, house, worker or supplier.

    Raises ValueError when money entries under it stop that. Otherwise the entries that
    must be kept are re-filed, the rest go with it (each with a history line of its own),
    and the plan that was carried out is returned.
    """
    plan = plan_for(db, obj)
    if not plan.allowed:
        raise ValueError(f"{label(obj)} cannot be deleted while it has " + " and ".join(g.phrase for g in plan.blocked) + ".")
    whole = label(obj)
    kept = "; ".join(f"{group.phrase} kept" for group in plan.kept)
    _refile(db, request, obj, plan)
    for group in plan.deleted:
        for row in group.rows:
            record(db, request, row, reason=reason, part_of=whole)
    record(db, request, obj, reason=reason, also=kept)
    for group in plan.deleted:
        _remove(db, type(group.rows[0]), [row.id for row in group.rows])
    _remove(db, type(obj), [obj.id])
    db.flush()
    db.expire_all()
    return plan


def category_in_use(db: Session, category: Category) -> int:
    """How many expenses are filed under an expense category."""
    return db.scalar(select(func.count()).select_from(Expense).where(Expense.category_id == category.id)) or 0


# ---------- the History page ----------

def _fallback(row: AuditLog) -> str:
    """Words for a delete recorded before history lines carried a summary."""
    try:
        was = json.loads(row.before_json or "{}")
    except ValueError:
        return ""
    for key in ("name", "description", "number", "address", "house_number"):
        if was.get(key):
            return str(was[key])
    return was.get("date") or ""


def history(db: Session, *, kind: str = "", text: str = "", before_id: int | None = None, limit: int = 100) -> list[dict]:
    """What has been deleted, most recent first."""
    query = select(AuditLog).where(AuditLog.action == "delete")
    if kind in KINDS:
        query = query.where(AuditLog.entity == kind)
    text = " ".join(text.split())[:80]
    if text:
        like = "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        query = query.where(or_(
            AuditLog.summary.ilike(like, escape="\\"),
            AuditLog.reason.ilike(like, escape="\\"),
            AuditLog.part_of.ilike(like, escape="\\"),
        ))
    if before_id:
        query = query.where(AuditLog.id < before_id)
    rows = db.scalars(query.order_by(AuditLog.id.desc()).limit(limit))
    return [
        {
            "id": row.id,
            "at": row.at,
            "kind": KINDS.get(row.entity, row.entity.replace("_", " ").capitalize()),
            "summary": row.summary or _fallback(row),
            "reason": row.reason,
            "part_of": row.part_of,
            "device": row.device,
        }
        for row in rows
    ]


def history_kinds(db: Session) -> list[tuple[str, str]]:
    """The kinds of entry that have a deletion on record, for the filter."""
    used = set(db.scalars(select(AuditLog.entity).where(AuditLog.action == "delete").distinct()))
    return [(key, name) for key, name in KINDS.items() if key in used]
