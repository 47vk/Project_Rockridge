"""Banking: the Cash, Digital and Credit card pages, and the entries made by hand on them.

Everything shown here is worked out from the payments and expenses entered elsewhere
(services/banking.py). The only things saved from these pages are deposits, withdrawals
and money moved between Cash and Digital.
"""
from __future__ import annotations

from datetime import date, timedelta
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from .. import methods
from ..auth import current_session
from ..db import get_db, set_setting
from ..models import BankEntry, BankEntryEdit
from ..money import format_cents, parse_cents, plain_amount
from ..services import banking, deleting, exports
from ..services.audit import audit, snapshot
from ..services.payments import RESULT_MESSAGE, change_payment, edit_form_values, edit_page
from ..util import parse_date
from ..web import consume_form_token, form_dict, get_or_404, redirect, render, today_for, void_row

router = APIRouter(dependencies=[Depends(current_session)])

ACCOUNTS = banking.ACCOUNTS
MOST_ROWS = 400  # the most transactions listed at once; a narrower period shows the rest


def _account(name: str) -> str:
    if name not in ACCOUNTS:
        raise HTTPException(status_code=404)
    return name


def _summary(book: banking.Book, account: str, today: date) -> dict:
    first, last = banking.month_bounds(today)
    money_in, money_out = book.in_and_out(account, first, last)
    return {"balance": book.balance(account), "month_in": money_in, "month_out": money_out}


@router.get("/banking")
def banking_home(request: Request, db: Session = Depends(get_db)):
    today = today_for(request)
    book = banking.book(db)
    return render(
        request,
        "banking.html",
        nav="banking",
        title="Banking",
        start=book.start,
        cash=_summary(book, "cash", today),
        digital=_summary(book, "digital", today),
        card=_summary(book, "card", today),
        unsorted=sorted(book.unsorted, key=lambda item: (item["line"].day, item["line"].key), reverse=True),
    )


# ---------- one side: Cash, Digital or the credit card ----------

def _periods(today: date, start: date | None) -> list[dict]:
    """The ready-made periods offered above the list."""
    first, last = banking.month_bounds(today)
    before_last = first - timedelta(days=1)
    return [
        {"key": "month", "label": "This month", "first": first, "last": last},
        {"key": "last", "label": "Last month", "first": before_last.replace(day=1), "last": before_last},
        {"key": "quarter", "label": "Last 3 months", "first": (first - timedelta(days=62)).replace(day=1), "last": last},
        {"key": "year", "label": "This year", "first": date(today.year, 1, 1), "last": date(today.year, 12, 31)},
        {"key": "all", "label": "Everything", "first": start, "last": None},
    ]


def _chosen(request: Request, today: date, start: date | None) -> dict:
    """The period, kind and words the list is narrowed to, from the query string."""
    q = request.query_params
    periods = _periods(today, start)
    error = None
    try:
        first, last = parse_date(q.get("from")), parse_date(q.get("to"))
    except ValueError as exc:
        first = last = None
        error = str(exc)
    key = q.get("period", "")
    if first or last:
        key = "custom"
        if first and last and last < first:
            first, last = last, first
    else:
        period = next((p for p in periods if p["key"] == key), periods[0])
        key, first, last = period["key"], period["first"], period["last"]
    kind = q.get("type", "")
    return {
        "periods": periods, "period": key, "first": first, "last": last, "error": error,
        "type": kind if kind in ("in", "out") else "",
        "mode": q.get("mode", "") if q.get("mode", "") in methods.LABELS else "",
        "q": q.get("q", "").strip()[:80],
    }


def _narrow(lines: list[banking.Line], chosen: dict) -> list[banking.Line]:
    """The lines of the chosen period that match the other filters."""
    words = chosen["q"].lower()
    out = []
    for line in lines:
        if chosen["type"] == "in" and not line.money_in:
            continue
        if chosen["type"] == "out" and not line.money_out:
            continue
        if chosen["mode"] and line.method != chosen["mode"]:
            continue
        if words and words not in f"{line.what} {line.who} {line.note}".lower():
            continue
        out.append(line)
    return out


def _voided(db: Session, account: str, start: date | None) -> list[BankEntry]:
    """Entries made by hand on this side and since voided: kept on screen, not counted."""
    if start is None:
        return []
    found = db.scalars(
        select(BankEntry)
        .where(BankEntry.voided_at.is_not(None), BankEntry.date >= start)
        .options(selectinload(BankEntry.edits))
        .order_by(BankEntry.date.desc(), BankEntry.id.desc())
    ).all()
    return [entry for entry in found if account in (entry.account, entry.to_account)]


@router.get("/banking/{account}.csv")
def banking_csv(account: str, request: Request, db: Session = Depends(get_db)):
    """The transactions of the chosen period as a spreadsheet, oldest first."""
    account = _account(account)
    book = banking.book(db)
    chosen = _chosen(request, today_for(request), book.start)
    lines = _narrow(book.between(account, chosen["first"], chosen["last"]), chosen)
    owed = account == "card"
    header = ["Date", "What", "Details", "How paid", "Charged" if owed else "In", "Paid off" if owed else "Out",
              "Owed after" if owed else "Balance after", "Note"]
    rows = [
        [
            line.day.isoformat(), line.what, exports.safe(line.who), line.method_label,
            plain_amount(line.money_in) if line.money_in else "", plain_amount(line.money_out) if line.money_out else "",
            plain_amount(line.balance), exports.safe(line.note),
        ]
        for line in lines
    ]
    name = f"banking-{account}_{chosen['first'].isoformat() if chosen['first'] else 'start'}_{(chosen['last'] or today_for(request)).isoformat()}.csv"
    return Response(
        content=exports.csv_text(header, rows),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@router.get("/banking/{account}")
def banking_account(account: str, request: Request, db: Session = Depends(get_db)):
    account = _account(account)
    today = today_for(request)
    book = banking.book(db)
    chosen = _chosen(request, today, book.start)
    in_period = book.between(account, chosen["first"], chosen["last"])
    lines = _narrow(in_period, chosen)
    shown = list(reversed(lines))  # newest first on the page
    months = banking.by_month(book.lines[account], today, book.start)
    modes = banking.by_method(lines) if account == "digital" else []
    return render(
        request,
        "banking_account.html",
        nav="banking",
        title=ACCOUNTS[account],
        account=account,
        label=ACCOUNTS[account],
        start=book.start,
        balance=book.balance(account),
        other="digital" if account == "cash" else "cash",
        months=months,
        flow=banking.flow_chart(months),
        chosen=chosen,
        period_in=sum(line.money_in for line in lines),
        period_out=sum(line.money_out for line in lines),
        # Where the money went. For the credit card: what was bought on it.
        went=banking.ranked(banking.by_group(lines, outgoing=account != "card")),
        entry_title=banking.entry_title,
        modes=modes,
        lines=shown[:MOST_ROWS],
        more=max(len(shown) - MOST_ROWS, 0),
        voided=_voided(db, account, book.start),
        csv_query=urlencode({k: v for k, v in request.query_params.items() if v}),
        reasons_in=banking.REASONS_IN,
        reasons_out=banking.REASONS_OUT,
        unsorted=len(book.unsorted),
    )


# ---------- entries made by hand ----------

def _entry_date(f: dict[str, str], today: date, start: date | None) -> date:
    """The date of a manual entry. It has to be a day Banking counts, and one that has come."""
    day = parse_date(f.get("date"))
    if day is None:
        raise ValueError("Enter the date.")
    if day > today:
        raise ValueError("The date cannot be in the future: enter it on the day the money moves.")
    if start is not None and day < start:
        raise ValueError(
            f"Banking counts entries from {start:%b} {start.day}, {start.year}. "
            "Choose that day or a later one, or change the start date in Settings."
        )
    return day


@router.post("/banking/{account}/entries")
def bank_entry_add(account: str, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)):
    """A deposit, a withdrawal, or money moved to the other side or onto the card's bill."""
    account = _account(account)
    back = f"/banking/{account}"
    kind = f.get("kind", "")
    # On the credit card's own page the only entry is a bill payment, made FROM Cash or Digital.
    source = f.get("from_account", "") if account == "card" else account
    try:
        if kind not in ("in", "out", "move") or source not in ("cash", "digital") or (account == "card" and kind != "move"):
            raise ValueError("Choose what kind of entry it is.")
        day = _entry_date(f, today_for(request), banking.start_date(db))
        cents = parse_cents(f.get("amount"))
        reason, to_account, method = "", None, None
        if kind == "move":
            to_account = "card" if account == "card" else f.get("to_account", "")
            if to_account not in ("cash", "digital", "card") or to_account == source:
                raise ValueError("Choose where the money is moved to.")
        else:
            reason = f.get("reason", "")
            if reason not in (banking.REASONS_IN if kind == "in" else banking.REASONS_OUT):
                raise ValueError("Choose what the money was for.")
        if "digital" in (source, to_account) and f.get("method"):
            method = methods.read(f, methods.BY_HAND)
        elif source == "digital" and kind != "move":
            method = methods.read(f, methods.BY_HAND)  # a deposit or withdrawal on Digital says how
    except ValueError as exc:
        return redirect(request, back, str(exc), "error")
    if not consume_form_token(db, f.get("form_token")):
        return redirect(request, back, "That entry was already saved.")
    entry = BankEntry(
        date=day, kind=kind, account=source, to_account=to_account, amount_cents=cents,
        reason=reason, method=method, note=f.get("note", "")[:500],
    )
    db.add(entry)
    audit(db, request, "create", entry)
    db.commit()
    warning = banking.cash_warning(db) if source == "cash" and kind != "in" else ""
    return redirect(request, back, f"Saved: {banking.entry_summary(entry)}." + warning)


def _entry_back(entry: BankEntry, f: dict[str, str] | None = None) -> str:
    """The page to return to after working on an entry: the side it was opened from."""
    side = (f or {}).get("side", "")
    return f"/banking/{side if side in (entry.account, entry.to_account) else entry.account}"


def _entry_edit_page(request: Request, entry: BankEntry, f: dict, errors: list[str], status_code: int = 200):
    on_digital = "digital" in (entry.account, entry.to_account)
    return edit_page(
        request,
        entry,
        f,
        errors,
        status_code=status_code,
        nav="banking",
        action=f"/bank-entries/{entry.id}/edit",
        back=_entry_back(entry, f),
        crumb=f"Banking / {ACCOUNTS[entry.account]}",
        subject=f"({banking.entry_title(entry)})",
        amount_label="Amount",
        offered=methods.BY_HAND if on_digital else (),
        fixed=(
            f"This is: {banking.entry_summary(entry)}. Its amount, date"
            f"{', how it was paid' if on_digital else ''} and note can be changed here. "
            "To change what kind of entry it is, delete it and enter it again."
        ),
    )


@router.get("/bank-entries/{entry_id}/edit")
def bank_entry_edit_form(entry_id: int, request: Request, db: Session = Depends(get_db)):
    entry = get_or_404(db, BankEntry, entry_id)
    if entry.voided_at is not None:
        return redirect(request, _entry_back(entry), "A voided entry cannot be changed.", "error")
    f = edit_form_values(entry) | {"side": request.query_params.get("side", "")}
    return _entry_edit_page(request, entry, f, [])


@router.post("/bank-entries/{entry_id}/edit")
def bank_entry_edit(entry_id: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)):
    """Change a manual entry's amount, date, way of paying or note. A new amount, date or
    way of paying needs a reason, kept under the entry like a change to any payment."""
    entry = get_or_404(db, BankEntry, entry_id)
    back = _entry_back(entry, f)
    if entry.voided_at is not None:
        return redirect(request, back, "A voided entry cannot be changed.", "error")
    before = snapshot(entry)
    on_digital = "digital" in (entry.account, entry.to_account)
    try:
        _entry_date(f, today_for(request), banking.start_date(db))
        result = change_payment(db, entry, BankEntryEdit, f, methods.BY_HAND if on_digital else ())
    except ValueError as exc:
        db.rollback()
        return _entry_edit_page(request, entry, f, [str(exc)], 400)
    if result != "same":
        audit(db, request, "update", entry, before=before)
        db.commit()
    warning = banking.cash_warning(db) if result == "changed" and "cash" in (entry.account, entry.to_account) else ""
    return redirect(request, back, RESULT_MESSAGE[result].replace("Payment", "Entry") + warning)


@router.post("/bank-entries/{entry_id}/void")
def bank_entry_void(entry_id: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)):
    entry = get_or_404(db, BankEntry, entry_id)
    back = _entry_back(entry, f)
    if entry.voided_at is not None:
        return redirect(request, back, "That entry is already void.", "error")
    if not f.get("reason"):
        return redirect(request, back, "Give a reason for voiding the entry.", "error")
    before = snapshot(entry)
    void_row(entry, f["reason"])
    audit(db, request, "void", entry, before=before)
    db.commit()
    warning = banking.cash_warning(db) if "cash" in (entry.account, entry.to_account) else ""
    return redirect(request, back, "Entry voided. It no longer counts." + warning)


@router.post("/bank-entries/{entry_id}/delete")
def bank_entry_delete(entry_id: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)):
    """Remove a manual entry for good. A line about it, with the reason, stays in the history."""
    entry = get_or_404(db, BankEntry, entry_id)
    back = _entry_back(entry, f)
    reason = f.get("reason", "")[:300]
    if not reason:
        return redirect(request, back, deleting.REASON_NEEDED, "error")
    summary = banking.entry_summary(entry)
    on_cash = "cash" in (entry.account, entry.to_account)
    deleting.delete_entry(db, request, entry, reason)
    db.commit()
    warning = banking.cash_warning(db) if on_cash else ""
    return redirect(request, back, f"Deleted: {summary}. It is listed in the history." + warning)


# ---------- Settings: the day Banking counts from ----------

@router.post("/settings/banking")
def banking_start_save(request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)):
    back = "/settings#banking"
    try:
        day = parse_date(f.get("start"))
    except ValueError as exc:
        return redirect(request, back, str(exc), "error")
    if day is None:
        return redirect(request, back, "Enter the day Banking counts from.", "error")
    if day > today_for(request):
        return redirect(request, back, "The start date cannot be in the future.", "error")
    set_setting(db, banking.START_KEY, day.isoformat())
    audit(db, request, "update", entity="settings")
    db.commit()
    book = banking.book(db)
    return redirect(
        request, back,
        f"Banking now counts entries dated from {day:%b} {day.day}, {day.year}. "
        f"Cash in hand is {format_cents(book.balance('cash'))} and Digital is {format_cents(book.balance('digital'))}.",
    )
