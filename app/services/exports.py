"""The spreadsheets the app can hand out: expenses, work days, payments, projects, and
the entries made by hand under Banking.

Used by the CSV links on the Reports page (for a chosen period) and by the full backup
(everything ever entered), so both always carry the same columns.
"""
from __future__ import annotations

import csv
import io
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from ..models import BankEntry, CustomerPayment, Expense, Project, SupplierPayment, WorkDay, WorkerPayment
from ..money import plain_amount
from ..web import METHOD_LABELS, SECTIONS
from . import banking
from .totals import project_totals

NAMES = ("expenses", "work-days", "payments", "projects", "banking")


def safe(text: str | None) -> str:
    """Stop a spreadsheet from treating typed text as a formula."""
    text = text or ""
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text


def csv_text(header: list[str], rows: list[list]) -> str:
    """The table as CSV. The BOM at the start makes Excel read accented names correctly."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(header)
    writer.writerows(rows)
    return "﻿" + buffer.getvalue()


def table(db: Session, name: str, start: date = date.min, end: date = date.max) -> tuple[list[str], list[list]] | None:
    """The header and rows of one export, for entries dated from `start` to `end`.

    Projects are not dated, so that export is always all of them. None for an unknown name.
    """
    if name == "expenses":
        rows = db.scalars(
            select(Expense)
            .where(Expense.date >= start, Expense.date <= end)
            .options(
                joinedload(Expense.project),
                joinedload(Expense.house),
                joinedload(Expense.category),
                joinedload(Expense.supplier),
            )
            .order_by(Expense.date, Expense.id)
        ).all()
        return (
            ["Date", "Project", "House", "Category", "Supplier", "Description", "Amount",
             "Paid", "Method", "Note", "Voided", "Void reason"],
            [
                [
                    e.date.isoformat(),
                    safe(e.project.name) if e.project else "General",
                    safe(e.house.house_number) if e.house else "",
                    safe(e.category.name),
                    safe(e.supplier.name) if e.supplier else "",
                    safe(e.description),
                    plain_amount(e.amount_cents),
                    "On account" if e.pay_status == "on_account" else "Paid",
                    METHOD_LABELS.get(e.method or "", ""),
                    safe(e.note),
                    "yes" if e.is_void else "",
                    safe(e.void_reason),
                ]
                for e in rows
            ],
        )

    if name == "work-days":
        rows = db.scalars(
            select(WorkDay)
            .where(WorkDay.date >= start, WorkDay.date <= end)
            .options(joinedload(WorkDay.worker), joinedload(WorkDay.project))
            .order_by(WorkDay.date, WorkDay.id)
        ).all()
        return (
            ["Date", "Worker", "Project", "Status", "Day", "Rate", "Pay"],
            [
                [
                    d.date.isoformat(),
                    safe(d.worker.name),
                    safe(d.project.name) if d.project else "General",
                    d.status,
                    "half" if d.half_days == 1 else "full",
                    plain_amount(d.rate_cents),
                    plain_amount(d.pay_cents),
                ]
                for d in rows
            ],
        )

    if name == "payments":
        out: list[list] = []
        for kind, model, who in (
            ("To worker", WorkerPayment, lambda p: p.worker.name),
            ("To supplier", SupplierPayment, lambda p: p.supplier.name),
            ("From customer", CustomerPayment, lambda p: p.project.name),
        ):
            for p in db.scalars(select(model).where(model.date >= start, model.date <= end)).all():
                out.append(
                    [
                        p.date.isoformat(),
                        kind,
                        safe(who(p)),
                        plain_amount(p.amount_cents),
                        METHOD_LABELS.get(p.method or "", ""),
                        safe(p.note),
                        "yes" if p.voided_at else "",
                        safe(p.void_reason),
                    ]
                )
        out.sort(key=lambda row: row[0])
        return ["Date", "Type", "Who", "Amount", "Method", "Note", "Voided", "Void reason"], out

    if name == "banking":
        # Deposits, withdrawals and moves made by hand under Banking. They exist nowhere
        # else, so without this table the spreadsheets could not be added up to what
        # Banking shows. Payments and expenses are in their own tables above.
        counts_from = banking.start_date(db)
        rows = db.scalars(
            select(BankEntry).where(BankEntry.date >= start, BankEntry.date <= end).order_by(BankEntry.date, BankEntry.id)
        ).all()

        def kind(e: BankEntry) -> str:
            if e.kind == "move":
                return "Credit card bill payment" if e.to_account == "card" else "Move"
            return "Deposit" if e.kind == "in" else "Withdrawal"

        def counted(e: BankEntry) -> str:
            if e.voided_at:
                return "no: voided"
            if counts_from is not None and e.date < counts_from:
                return "no: dated before the day Banking counts from"
            return "yes"

        lines = [
            [
                e.date.isoformat(),
                kind(e),
                banking.ACCOUNTS[e.account] if e.kind != "in" else "",
                banking.ACCOUNTS[e.to_account] if e.kind == "move" else banking.ACCOUNTS[e.account] if e.kind == "in" else "",
                plain_amount(e.amount_cents),
                banking.entry_title(e),
                METHOD_LABELS.get(e.method or "", ""),
                safe(e.note),
                "yes" if e.voided_at else "",
                safe(e.void_reason),
                counted(e),
            ]
            for e in rows
        ]
        # What the credit card already owed on the day Banking starts is a setting, not an
        # entry. It gets a line here, on that day, so that what is owed on the card can be
        # added up from the spreadsheets as well.
        opening = banking.card_opening(db)
        if opening and counts_from is not None and start <= counts_from <= end:
            earlier = sum(1 for e in rows if e.date < counts_from)
            lines.insert(earlier, [
                counts_from.isoformat(), "Owed on the card at the start", "", banking.ACCOUNTS["card"],
                plain_amount(opening), "As set in Settings", "", "", "", "", "yes",
            ])
        return (
            ["Date", "Type", "From", "To", "Amount", "What it is", "How", "Note", "Voided", "Void reason",
             "Counted in Banking"],
            lines,
        )

    if name == "projects":
        totals = project_totals(db)
        rows = db.scalars(
            select(Project).options(joinedload(Project.houses)).order_by(Project.section, Project.name)
        ).unique().all()
        return (
            ["Section", "Type", "Project", "Houses", "Customer", "Status", "Agreed price",
             "Received", "Customer owes", "Expenses", "Labour", "Profit so far"],
            [
                [
                    SECTIONS[p.section],
                    p.kind_label,
                    safe(p.name),
                    safe(", ".join(h.house_number for h in p.houses)),
                    safe(p.customer_name),
                    p.status,
                    plain_amount(totals[p.id]["price"]),
                    plain_amount(totals[p.id]["received"]),
                    plain_amount(totals[p.id]["owes"]),
                    plain_amount(totals[p.id]["expenses"]),
                    plain_amount(totals[p.id]["labour"]),
                    plain_amount(totals[p.id]["profit"]),
                ]
                for p in rows
            ],
        )

    return None
