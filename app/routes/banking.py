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
from ..web import IN_FUTURE, consume_form_token, form_dict, get_or_404, redirect, render, today_for, void_row

router = APIRouter(dependencies=[Depends(current_session)])

ACCOUNTS = banking.ACCOUNTS
MOST_ROWS = 400  # the most transactions listed at once; a narrower period shows the rest


def _long(day: date) -> str:
    return f"{day:%b} {day.day}, {day.year}"


def _account(name: str) -> str:
    if name not in ACCOUNTS:
        raise HTTPException(status_code=404)
    return name


def _summary(book: banking.Book, account: str, today: date) -> dict:
    first, last = banking.month_bounds(today)
    money_in, money_out = book.in_and_out(account, first, last)
    # While the start date falls inside this month, "this month" would name days that are not counted.
    part = book.start is not None and book.start > first
    return {
        "balance": book.balance(account), "month_in": money_in, "month_out": money_out,
        "month_label": f"since {book.start:%b} {book.start.day}" if part else "this month",
    }


@router.get("/banking")
def banking_home(request: Request, db: Session = Depends(get_db)):
    today = today_for(request)
    book = banking.book(db)
    ahead = {name: len(book.ahead(name, today)) for name in ACCOUNTS}
    return render(
        request,
        "banking.html",
        nav="banking",
        title="Banking",
        start=book.start,
        cash=_summary(book, "cash", today),
        digital=_summary(book, "digital", today),
        card=_summary(book, "card", today),
        card_opening=book.card_opening,
        # Entries dated after today, saved before such a date was refused: counted, and pointed out.
        ahead={name: count for name, count in ahead.items() if count},
        ahead_from=(today + timedelta(days=1)).isoformat(),
        accounts=ACCOUNTS,
        unsorted=sorted(book.unsorted, key=lambda item: item["line"].order, reverse=True),
    )


# ---------- one side: Cash, Digital or the credit card ----------

def _periods(today: date) -> list[dict]:
    """The ready-made periods offered above the list. "Everything" has no first or last
    day: it is whatever Banking counts."""
    first, last = banking.month_bounds(today)
    before_last = first - timedelta(days=1)
    return [
        {"key": "month", "label": "This month", "first": first, "last": last},
        {"key": "last", "label": "Last month", "first": before_last.replace(day=1), "last": before_last},
        # This month and the two before it: three calendar months.
        {"key": "quarter", "label": "Last 3 months", "first": banking.months_before(first, 2), "last": last},
        {"key": "year", "label": "This year", "first": date(today.year, 1, 1), "last": date(today.year, 12, 31)},
        {"key": "all", "label": "Everything", "first": None, "last": None},
    ]


def _chosen(request: Request, today: date, start: date | None) -> dict:
    """The period, kind and words the list is narrowed to, from the query string.

    Nothing dated before the start date is counted. So a period that begins earlier is
    named, added up and downloaded from the start date ("Dec 22 to Dec 31", not "Dec 1
    to Dec 31"), and one that ends before it says that nothing in it is counted.
    """
    q = request.query_params
    periods = _periods(today)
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
    typed_first, typed_last = first, last

    before_start = start is not None and last is not None and last < start
    cut = start is not None and first is not None and first < start and not before_start
    if start is not None and not before_start and (first is None or first < start):
        first = start
    if before_start:
        span = f"{_long(typed_first)} to {_long(last)}" if typed_first else f"Up to {_long(last)}"
    elif first is None:
        span = "Everything" if last is None else f"Up to {_long(last)}"
    elif last is None:
        span = f"Everything since {_long(first)}" if key == "all" else f"From {_long(first)} on"
    else:
        span = f"{_long(first)} to {_long(last)}"
    kind = q.get("type", "")
    return {
        "periods": periods, "period": key, "first": first, "last": last, "error": error,
        "typed_first": typed_first, "typed_last": typed_last, "span": span, "cut": cut, "before_start": before_start,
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
    """Entries made by hand on this side and since voided: kept on screen, not counted.
    Those dated before the start date are listed with the rest of that kind (below)."""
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
    today = today_for(request)
    book = banking.book(db)
    chosen = _chosen(request, today, book.start)
    lines = _narrow(book.between(account, chosen["first"], chosen["last"]), chosen)
    owed = account == "card"
    header = ["Date", "What", "Details", "How paid", "Charged" if owed else "In",
              "Paid off or refunded" if owed else "Out", "Owed after" if owed else "Balance after", "Note"]
    rows = [
        [
            line.day.isoformat(), line.what, exports.safe(line.who), line.method_label,
            plain_amount(line.money_in) if line.money_in else "", plain_amount(line.money_out) if line.money_out else "",
            plain_amount(line.balance), exports.safe(line.note),
        ]
        for line in lines
    ]
    # Named for the days it really covers: from the start date when the period began earlier.
    first = chosen["first"] or chosen["typed_first"]
    last = chosen["last"] or max([today] + [line.day for line in lines[-1:]])
    name = f"banking-{account}_{first.isoformat() if first else 'start'}_{last.isoformat()}.csv"
    return Response(
        content=exports.csv_text(header, rows),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


def _account_page(
    request: Request, db: Session, account: str, *, f: dict | None = None, errors: list[str] | None = None,
    status_code: int = 200,
):
    """One side's page. `f` and `errors` are for a form on it that was refused: it comes
    back opened, with what was typed still in it and the reason beside it."""
    today = today_for(request)
    book = banking.book(db)
    chosen = _chosen(request, today, book.start)
    lines = _narrow(book.between(account, chosen["first"], chosen["last"]), chosen)
    shown = list(reversed(lines))  # newest first on the page
    months = banking.by_month(book.lines[account], today, book.start)
    modes = banking.by_method(lines) if account == "digital" else []
    period_out = sum(line.money_out for line in lines)
    # On the card a return lowers what is owed, as a bill payment does, but it is not money
    # paid: the two are added up apart.
    refunded = sum(line.money_out for line in lines if line.kind == "expense") if account == "card" else 0
    ahead = book.ahead(account, today)
    return render(
        request,
        "banking_account.html",
        status_code=status_code,
        nav="banking",
        title=ACCOUNTS[account],
        account=account,
        label=ACCOUNTS[account],
        start=book.start,
        balance=book.balance(account),
        opening=book.card_opening if account == "card" else 0,
        other="digital" if account == "cash" else "cash",
        months=months,
        flow=banking.flow_chart(months),
        moved=book.moved(account),
        chosen=chosen,
        period_in=sum(line.money_in for line in lines),
        period_out=period_out,
        period_paid=period_out - refunded,
        period_refunded=refunded,
        # Where the money went. For the credit card: what was bought on it.
        went=banking.ranked(banking.by_group(lines, outgoing=account != "card")),
        entry_title=banking.entry_title,
        modes=modes,
        lines=shown[:MOST_ROWS],
        more=max(len(shown) - MOST_ROWS, 0),
        voided=_voided(db, account, book.start),
        before=banking.entries_before_start(db, book.start, account),
        ahead={
            "count": len(ahead),
            "money_in": sum(line.money_in for line in ahead),
            "money_out": sum(line.money_out for line in ahead),
            "from": (today + timedelta(days=1)).isoformat(),
        } if ahead else None,
        csv_query=urlencode({k: v for k, v in request.query_params.items() if v}),
        reasons_in=banking.REASONS_IN,
        reasons_out=banking.REASONS_OUT,
        unsorted=len(book.unsorted),
        f=f or {},
        errors=errors or [],
    )


@router.get("/banking/{account}")
def banking_account(account: str, request: Request, db: Session = Depends(get_db)):
    return _account_page(request, db, _account(account))


# ---------- entries made by hand ----------

def _entry_date(f: dict[str, str], today: date, start: date | None, current: date | None = None) -> date:
    """The date of a manual entry. It has to be a day Banking counts, and one that has
    come. An entry that is being changed may keep the date it has (`current`), whatever
    it is: only a new date is checked."""
    day = parse_date(f.get("date"))
    if day is None:
        raise ValueError("Enter the date.")
    if day == current:
        return day
    if day > today:
        raise ValueError(IN_FUTURE)
    if start is not None and day < start:
        raise ValueError(
            f"Banking counts entries from {_long(start)}. "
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
    cash_before = banking.cash_in_hand(db)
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
        # Nothing was saved. The page comes back with the form as it was typed.
        return _account_page(request, db, account, f=f, errors=[str(exc)], status_code=400)
    if not consume_form_token(db, f.get("form_token")):
        return redirect(request, back, "That entry was already saved.")
    entry = BankEntry(
        date=day, kind=kind, account=source, to_account=to_account, amount_cents=cents,
        reason=reason, method=method, note=f.get("note", "")[:500],
    )
    db.add(entry)
    audit(db, request, "create", entry)
    db.commit()
    return redirect(request, back, f"Saved: {banking.entry_summary(entry)}." + banking.cash_warning(db, cash_before))


def _entry_back(entry: BankEntry, f: dict[str, str] | None = None) -> str:
    """The page to return to after working on an entry: the side it was opened from."""
    side = (f or {}).get("side", "")
    return f"/banking/{side if side in (entry.account, entry.to_account) else entry.account}"


def _entry_edit_page(request: Request, db: Session, entry: BankEntry, f: dict, errors: list[str], status_code: int = 200):
    on_digital = "digital" in (entry.account, entry.to_account)
    start = banking.start_date(db)
    not_counted = (
        f" It is dated before {_long(start)}, the day Banking counts from, so it counts in no balance."
        if start is not None and entry.date < start else ""
    )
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
        # A move need not say how it went, so the way can also be taken off again.
        optional=on_digital and entry.kind == "move",
        fixed=(
            f"This is: {banking.entry_summary(entry)}. Its amount, date"
            f"{', how it was paid' if on_digital else ''} and note can be changed here. "
            "To change what kind of entry it is, delete it and enter it again." + not_counted
        ),
    )


@router.get("/bank-entries/{entry_id}/edit")
def bank_entry_edit_form(entry_id: int, request: Request, db: Session = Depends(get_db)):
    entry = get_or_404(db, BankEntry, entry_id)
    if entry.voided_at is not None:
        return redirect(request, _entry_back(entry), "A voided entry cannot be changed.", "error")
    f = edit_form_values(entry) | {"side": request.query_params.get("side", "")}
    return _entry_edit_page(request, db, entry, f, [])


@router.post("/bank-entries/{entry_id}/edit")
def bank_entry_edit(entry_id: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)):
    """Change a manual entry's amount, date, way of paying or note. A new amount, date or
    way of paying needs a reason, kept under the entry like a change to any payment."""
    entry = get_or_404(db, BankEntry, entry_id)
    back = _entry_back(entry, f)
    if entry.voided_at is not None:
        return redirect(request, back, "A voided entry cannot be changed.", "error")
    before = snapshot(entry)
    cash_before = banking.cash_in_hand(db)
    on_digital = "digital" in (entry.account, entry.to_account)
    today = today_for(request)
    try:
        _entry_date(f, today, banking.start_date(db), current=entry.date)
        result = change_payment(
            db, entry, BankEntryEdit, f, methods.BY_HAND if on_digital else (), today,
            optional=on_digital and entry.kind == "move",
        )
    except ValueError as exc:
        db.rollback()
        return _entry_edit_page(request, db, entry, f, [str(exc)], 400)
    if result != "same":
        audit(db, request, "update", entry, before=before)
        db.commit()
    warning = banking.cash_warning(db, cash_before) if result == "changed" else ""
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
    cash_before = banking.cash_in_hand(db)
    void_row(entry, f["reason"])
    audit(db, request, "void", entry, before=before)
    db.commit()
    return redirect(request, back, "Entry voided. It no longer counts." + banking.cash_warning(db, cash_before))


@router.post("/bank-entries/{entry_id}/delete")
def bank_entry_delete(entry_id: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)):
    """Remove a manual entry for good. A line about it, with the reason, stays in the history."""
    entry = get_or_404(db, BankEntry, entry_id)
    back = _entry_back(entry, f)
    reason = f.get("reason", "")[:300]
    if not reason:
        return redirect(request, back, deleting.REASON_NEEDED, "error")
    summary = banking.entry_summary(entry)
    cash_before = banking.cash_in_hand(db)
    deleting.delete_entry(db, request, entry, reason)
    db.commit()
    return redirect(
        request, back, f"Deleted: {summary}. It is listed in the history." + banking.cash_warning(db, cash_before)
    )


# ---------- Settings: the day Banking counts from, and what the card owed that day ----------

@router.post("/settings/banking")
def banking_settings_save(request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)):
    back = "/settings#banking"
    was = banking.settings_now(db)
    try:
        day = parse_date(f.get("start"))
    except ValueError as exc:
        return redirect(request, back, str(exc), "error")
    if day is None:
        return redirect(request, back, "Enter the day Banking counts from.", "error")
    if day > today_for(request):
        return redirect(request, back, "The start date cannot be in the future.", "error")
    opening = was["card_opening"]
    if "card_opening" in f:  # a page loaded before this box existed does not send it: left as it is
        try:
            opening = parse_cents(f["card_opening"] or "0", allow_zero=True)
        except ValueError as exc:
            return redirect(request, back, f"Owed on the credit card: {exc}", "error")
    now = {"start": day.isoformat(), "card_opening": opening}
    if now == was:
        return redirect(request, back, "Nothing was changed.")
    set_setting(db, banking.START_KEY, now["start"])
    set_setting(db, banking.CARD_OPENING_KEY, str(opening))
    # Every balance follows from these two, so the record keeps what they were and what they became.
    audit(
        db, request, "update", entity=banking.SETTINGS_ENTITY, before=was, after=now,
        summary=banking.change_text(was, now),
    )
    db.commit()
    book = banking.book(db)
    message = (
        f"Banking now counts entries dated from {_long(day)}. "
        f"Cash in hand is {format_cents(book.balance('cash'))} and Digital is {format_cents(book.balance('digital'))}."
    )
    if opening or book.balance("card"):
        message += f" Owed on the credit card is {format_cents(book.balance('card'))}"
        message += f", counting {format_cents(opening)} owed on that day." if opening else "."
    left = len(banking.entries_before_start(db, day))
    if left:
        message += (
            f" {left} entr{'ies' if left != 1 else 'y'} made by hand {'are' if left != 1 else 'is'} dated before "
            f"that day and {'are' if left != 1 else 'is'} not counted now. "
            f"{'They are' if left != 1 else 'It is'} listed at the foot of the Banking page it was made on."
        )
    return redirect(request, back, message)
