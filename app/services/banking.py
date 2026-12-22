"""Banking: Cash, Digital and the credit card, worked out from what is already entered.

THE RULE THAT KEEPS IT EXACT: Banking keeps no copy of any payment.

A payment from a client, a payment to a worker or a supplier, and an expense paid at
once are each entered once, where they always were. Banking reads them, every time it
is opened, and adds them up. So a payment that is changed, voided or deleted is changed,
gone or gone here too, with nothing to keep in step and nothing that can disagree.

The only entries that belong to Banking alone are the ones made by hand on its pages:
a deposit, a withdrawal, or money moved between Cash and Digital (models.BankEntry).

What moves a balance:

    payment from a client        in
    payment to a worker          out
    payment to a supplier        out
    expense paid at once         out   (a return, entered as a negative expense, is in)
    expense on account           nothing: the money moves when the supplier is paid
    deposit / withdrawal         in / out
    move                         out of one side, into the other
    anything voided              not counted

Which side: how the entry was paid (methods.account_of). Cash is Cash; e-transfer,
cheque, direct deposit, debit card and "other digital" are Digital. A purchase on a
CREDIT card takes nothing from the bank that day, so it is counted as owed on the card;
paying the card's bill (a move to 'card') is what takes the money out of Digital.

Banking counts entries dated from its start date on (Settings). Both balances start
from zero that day. Entries dated earlier are left exactly as they are everywhere else
in the app; they simply do not move these balances.

The balances are running totals of what has been entered. Cash in hand below zero means
money that came in was never entered, and the page says so; nothing is ever refused
for that reason, because the payment being recorded really happened.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload, selectinload

from .. import methods
from ..db import get_setting, set_setting
from ..models import BankEntry, CustomerPayment, Expense, SupplierPayment, WorkerPayment
from ..money import format_cents

START_KEY = "banking_start"
ACCOUNTS = methods.ACCOUNTS

# Why money was put in or taken out by hand.
REASONS_IN = {"owner": "Owner put money in", "loan": "Loan received", "other": "Other money in"}
REASONS_OUT = {
    "owner": "Owner took money out",
    "fee": "Bank fee",
    "tax": "Tax payment",
    "loan": "Loan payment",
    "other": "Other money out",
}


# ---------- the start date ----------

def start_date(db: Session) -> date | None:
    text = get_setting(db, START_KEY, "")
    try:
        return date.fromisoformat(text) if text else None
    except ValueError:
        return None


def ensure_start(db: Session, today: date) -> date:
    """Banking counts from the day it was first switched on, unless the owner chose
    another day in Settings. Called when the app starts."""
    start = start_date(db)
    if start is None:
        start = today
        set_setting(db, START_KEY, start.isoformat())
    return start


# ---------- what a manual entry is called ----------

def entry_title(entry: BankEntry, seen_from: str | None = None) -> str:
    """'Owner put money in', 'Moved to Digital', 'Credit card bill paid'. A move reads
    differently on the side the money left and the side it reached."""
    if entry.kind == "in":
        return REASONS_IN.get(entry.reason, "Money in")
    if entry.kind == "out":
        return REASONS_OUT.get(entry.reason, "Money out")
    if seen_from is not None and seen_from == entry.to_account:
        if entry.to_account == "card":
            return f"Bill paid from {ACCOUNTS[entry.account]}"
        return f"Moved from {ACCOUNTS[entry.account]}"
    if entry.to_account == "card":
        return "Credit card bill paid"
    return f"Moved to {ACCOUNTS[entry.to_account]}"


def entry_summary(entry: BankEntry) -> str:
    """One line for the history and for alerts: 'Withdrawal of $200.00 from Cash, Bank fee'."""
    if entry.kind == "move":
        return f"{format_cents(entry.amount_cents)} from {ACCOUNTS[entry.account]}: {entry_title(entry)}"
    word = "Deposit" if entry.kind == "in" else "Withdrawal"
    side = "into" if entry.kind == "in" else "from"
    return f"{word} of {format_cents(entry.amount_cents)} {side} {ACCOUNTS[entry.account]}, {entry_title(entry)}"


# ---------- the book ----------

@dataclass
class Line:
    """One movement on one side of Banking."""

    day: date
    stamp: datetime  # when it was entered: orders the entries of one day
    key: str  # 'client-12': which entry this is
    account: str  # cash | digital | card
    cents: int  # cash and digital: + in, - out. card: + charged, - paid off
    kind: str  # client | worker | supplier | expense | manual
    what: str  # "Payment from client"
    who: str  # "Maple Grove, house 12"
    href: str  # where it was entered
    method: str | None
    group: str  # what it counts under in "where the money went"
    note: str = ""
    entry: BankEntry | None = None  # for an entry made by hand, so the row can change it
    balance: int = 0  # the balance after it, filled in once the lines are in order

    @property
    def money_in(self) -> int:
        return max(self.cents, 0)

    @property
    def money_out(self) -> int:
        return max(-self.cents, 0)

    @property
    def method_label(self) -> str:
        return methods.LABELS.get(self.method or "", "")


class Book:
    """Every movement since the start date, on each side, in order, with the balance
    after each. Built fresh from the database whenever it is needed."""

    def __init__(self, db: Session, start: date | None):
        self.start = start
        self.lines: dict[str, list[Line]] = {name: [] for name in ACCOUNTS}
        self.unsorted: list[dict] = []  # dated from the start on, but not said how they were paid
        if start is not None:
            self._load(db, start)
        for lines in self.lines.values():
            lines.sort(key=lambda line: (line.day, line.stamp, line.key))
            total = 0
            for line in lines:
                total += line.cents
                line.balance = total

    # -- reading the entries --

    def _place(self, line: Line, amount: int, money_in: bool, edit: str) -> None:
        """Put a payment on the side its method says. `amount` is what was received
        (money_in) or what was paid out; a negative amount paid out is a refund."""
        account = methods.account_of(line.method, money_in)
        if account is None:
            self.unsorted.append({"line": line, "amount": amount, "edit": edit, "money_in": money_in})
            return
        line.account = account
        if money_in:
            line.cents = amount
        elif account == "card":
            line.cents = amount  # bought on the card: what is owed goes up
        else:
            line.cents = -amount
        self.lines[account].append(line)

    def _load(self, db: Session, start: date) -> None:
        clients = db.scalars(
            select(CustomerPayment)
            .where(CustomerPayment.voided_at.is_(None), CustomerPayment.date >= start)
            .options(joinedload(CustomerPayment.project), joinedload(CustomerPayment.house))
        )
        for p in clients:
            where = f"{p.project.name}, house {p.house.house_number}" if p.house else p.project.name
            customer = (p.house.customer_name if p.house else "") or p.project.customer_name
            anchor = f"#house-{p.house_id}" if p.house_id else ""
            self._place(
                Line(
                    day=p.date, stamp=p.created_at, key=f"client-{p.id}", account="", cents=0, kind="client",
                    what="Payment from client", who=" · ".join(part for part in (where, customer) if part),
                    href=f"/project/{p.project_id}/finance{anchor}", method=p.method, group=p.project.name, note=p.note,
                ),
                p.amount_cents, True, f"/customer-payments/{p.id}/edit",
            )

        workers = db.scalars(
            select(WorkerPayment)
            .where(WorkerPayment.voided_at.is_(None), WorkerPayment.date >= start)
            .options(joinedload(WorkerPayment.worker))
        )
        for p in workers:
            self._place(
                Line(
                    day=p.date, stamp=p.created_at, key=f"worker-{p.id}", account="", cents=0, kind="worker",
                    what="Paid to worker", who=p.worker.name, href=f"/workers/{p.worker_id}#payments",
                    method=p.method, group="Workers", note=p.note,
                ),
                p.amount_cents, False, f"/worker-payments/{p.id}/edit",
            )

        suppliers = db.scalars(
            select(SupplierPayment)
            .where(SupplierPayment.voided_at.is_(None), SupplierPayment.date >= start)
            .options(joinedload(SupplierPayment.supplier))
        )
        for p in suppliers:
            self._place(
                Line(
                    day=p.date, stamp=p.created_at, key=f"supplier-{p.id}", account="", cents=0, kind="supplier",
                    what="Paid to supplier", who=p.supplier.name, href=f"/suppliers/{p.supplier_id}",
                    method=p.method, group="Suppliers", note=p.note,
                ),
                p.amount_cents, False, f"/supplier-payments/{p.id}/edit",
            )

        expenses = db.scalars(
            select(Expense)
            .where(Expense.voided_at.is_(None), Expense.pay_status == "paid", Expense.date >= start)
            .options(joinedload(Expense.category), joinedload(Expense.project), joinedload(Expense.supplier))
        )
        for e in expenses:
            parts = (e.category.name, e.description, e.project.name if e.project else "General",
                     e.supplier.name if e.supplier else "")
            self._place(
                Line(
                    day=e.date, stamp=e.created_at, key=f"expense-{e.id}", account="", cents=0, kind="expense",
                    what="Return or refund" if e.amount_cents < 0 else "Expense",
                    who=" · ".join(part for part in parts if part), href=f"/expenses/{e.id}/edit",
                    method=e.method, group=e.category.name, note=e.note,
                ),
                e.amount_cents, False, f"/expenses/{e.id}/edit",
            )

        entries = db.scalars(
            select(BankEntry)
            .where(BankEntry.voided_at.is_(None), BankEntry.date >= start)
            .options(selectinload(BankEntry.edits))
        )
        for e in entries:
            base = dict(day=e.date, stamp=e.created_at, kind="manual", who="", href="", note=e.note, entry=e)
            title = entry_title(e)
            if e.kind == "move":
                self.lines[e.account].append(Line(
                    key=f"manual-{e.id}-from", account=e.account, cents=-e.amount_cents, what=title,
                    method=e.method if e.account == "digital" else None, group=title, **base,
                ))
                arrives = -e.amount_cents if e.to_account == "card" else e.amount_cents
                self.lines[e.to_account].append(Line(
                    key=f"manual-{e.id}-to", account=e.to_account, cents=arrives, what=entry_title(e, e.to_account),
                    method=e.method if e.to_account == "digital" else None, group=title, **base,
                ))
            else:
                cents = e.amount_cents if e.kind == "in" else -e.amount_cents
                self.lines[e.account].append(Line(
                    key=f"manual-{e.id}", account=e.account, cents=cents, what=title,
                    method=e.method if e.account == "digital" else None, group=title, **base,
                ))

    # -- reading the book --

    def balance(self, account: str) -> int:
        lines = self.lines[account]
        return lines[-1].balance if lines else 0

    def between(self, account: str, first: date | None, last: date | None) -> list[Line]:
        return [
            line for line in self.lines[account]
            if (first is None or line.day >= first) and (last is None or line.day <= last)
        ]

    def in_and_out(self, account: str, first: date, last: date) -> tuple[int, int]:
        lines = self.between(account, first, last)
        return sum(line.money_in for line in lines), sum(line.money_out for line in lines)


def book(db: Session) -> Book:
    return Book(db, start_date(db))


def cash_warning(db: Session) -> str:
    """After a cash payment is saved: says so when cash in hand is now below zero.
    The payment is never refused for it."""
    balance = book(db).balance("cash")
    if balance >= 0:
        return ""
    return (
        f" Cash in hand is now {format_cents(balance)}, below zero: some cash that came in has not been "
        "entered. Add it under Banking, Cash."
    )


# ---------- figures for the pages ----------

def month_bounds(day: date) -> tuple[date, date]:
    first = day.replace(day=1)
    following = (first + timedelta(days=32)).replace(day=1)
    return first, following - timedelta(days=1)


def by_group(lines: list[Line], outgoing: bool = True, most: int = 7) -> list[tuple[str, int]]:
    """Where the money went (or came from), largest first. Beyond `most` groups the
    smallest are added together as 'Everything else', so the chart stays readable."""
    totals: dict[str, int] = {}
    for line in lines:
        cents = line.money_out if outgoing else line.money_in
        if cents:
            totals[line.group] = totals.get(line.group, 0) + cents
    ranked = sorted(totals.items(), key=lambda item: (-item[1], item[0]))
    if len(ranked) > most:
        ranked = ranked[: most - 1] + [("Everything else", sum(cents for _name, cents in ranked[most - 1:]))]
    return ranked


def by_method(lines: list[Line]) -> list[dict]:
    """Money in and out by how it was paid, for the Digital page."""
    totals: dict[str, list[int]] = {}
    for line in lines:
        label = line.method_label or "Not said"
        pair = totals.setdefault(label, [0, 0])
        pair[0] += line.money_in
        pair[1] += line.money_out
    return [
        {"name": name, "money_in": pair[0], "money_out": pair[1]}
        for name, pair in sorted(totals.items(), key=lambda item: (-(item[1][0] + item[1][1]), item[0]))
    ]


def ranked(groups: list[tuple[str, int]]) -> list[dict]:
    """Rows for a ranked bar list: each group's amount, its bar as a share of the
    largest (so the longest bar fills the track), and its share of the total."""
    total = sum(cents for _name, cents in groups)
    largest = max((cents for _name, cents in groups), default=0)
    return [
        {
            "name": name,
            "cents": cents,
            "bar": round(100 * cents / largest, 2) if largest else 0,
            "share": round(100 * cents / total) if total else 0,
        }
        for name, cents in groups
    ]


def compact(cents: int, short: bool) -> str:
    """An axis figure: in full ('$2,500') on an axis that stays under $10,000, otherwise
    short ('$12K', '$1.5M'). One style for the whole axis."""
    dollars = abs(cents) / 100
    if not short:
        return f"${dollars:,.0f}"
    if dollars >= 1_000_000:
        return f"${dollars / 1_000_000:.1f}".rstrip("0").rstrip(".") + "M"
    if dollars >= 1_000:
        return f"${dollars / 1_000:.1f}".rstrip("0").rstrip(".") + "K"
    return f"${dollars:,.0f}"


def _step(largest: int) -> int:
    """A round gridline step (1, 2 or 5 times a power of ten, in cents) that puts at
    most three lines on the larger side of the baseline."""
    step = 100  # one dollar
    while True:
        for factor in (1, 2, 5):
            if largest <= 3 * factor * step:
                return factor * step
        step *= 10


FLOW_HEIGHT = 230  # the plot's height in CSS pixels; the template and the stylesheet use the same
_TOP, _BOTTOM = 18, 40  # room above for a figure; below for a figure and the month names
BAR_WIDTH = 18


def flow_chart(months: list[dict]) -> dict | None:
    """Where everything goes in the 'in and out by month' chart.

    Money in is a column above a baseline and money out a column below it, on one
    scale, so the two can be compared by length. Positions down the page are in pixels
    (the chart has a fixed height); positions across are percentages, so the chart
    fits any width without its text being scaled. None when there is nothing to draw.
    """
    top_most = max((m["money_in"] for m in months), default=0)
    bottom_most = max((m["money_out"] for m in months), default=0)
    if not months or (top_most == 0 and bottom_most == 0):
        return None
    step = _step(max(top_most, bottom_most))
    above = -(-top_most // step) * step  # rounded up to a whole step
    below = -(-bottom_most // step) * step
    room = FLOW_HEIGHT - _TOP - _BOTTOM
    scale = room / (above + below)
    baseline = _TOP + above * scale
    short = max(above, below) >= 1_000_000  # $10,000 or more somewhere on the axis

    ticks = [{"y": round(baseline, 1), "label": "$0", "zero": True}]
    for n in range(1, above // step + 1):
        ticks.append({"y": round(baseline - n * step * scale, 1), "label": compact(n * step, short), "zero": False})
    for n in range(1, below // step + 1):
        ticks.append({"y": round(baseline + n * step * scale, 1), "label": compact(n * step, short), "zero": False})

    width = 100 / len(months)
    bands = []
    for index, month in enumerate(months):
        tall_in = month["money_in"] * scale
        tall_out = month["money_out"] * scale
        net = month["money_in"] - month["money_out"]
        bands.append({
            **month,
            "left": round(index * width, 3),
            "width": round(width, 3),
            # A one-pixel gap either side of the baseline keeps the two columns apart.
            "in_y": round(baseline - tall_in, 1), "in_h": round(max(tall_in - 1, 0), 1),
            "out_y": round(baseline + 1, 1), "out_h": round(max(tall_out - 1, 0), 1),
            "net": net,
            "last": index == len(months) - 1,
            # On a narrow screen a long run of months names every other one, ending on the latest.
            "skip": len(months) > 6 and (len(months) - 1 - index) % 2 == 1,
            "in_label": compact(month["money_in"], True) if month["money_in"] else "",
            "out_label": compact(month["money_out"], True) if month["money_out"] else "",
        })
    return {
        "height": FLOW_HEIGHT, "baseline": round(baseline, 1), "ticks": ticks, "bands": bands,
        "label_y": FLOW_HEIGHT - 8, "plot_bottom": FLOW_HEIGHT - _BOTTOM, "bar": BAR_WIDTH,
    }


def by_month(lines: list[Line], until: date, start: date | None, months: int = 12) -> list[dict]:
    """Money in and out for each of the last `months` months up to `until`, oldest first.
    Months before Banking started are left out."""
    firsts = []
    first = until.replace(day=1)
    for _ in range(months):
        firsts.append(first)
        first = (first - timedelta(days=1)).replace(day=1)
    firsts.reverse()
    if start is not None:
        firsts = [f for f in firsts if month_bounds(f)[1] >= start]
    totals = {f: [0, 0] for f in firsts}
    for line in lines:
        pair = totals.get(line.day.replace(day=1))
        if pair is not None:
            pair[0] += line.money_in
            pair[1] += line.money_out
    return [
        {"first": f, "label": f"{f:%b}", "long": f"{f:%B} {f.year}", "money_in": pair[0], "money_out": pair[1]}
        for f, pair in totals.items()
    ]
