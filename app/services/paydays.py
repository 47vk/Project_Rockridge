"""Which days a payment to a worker is for, and the worker's calendar built from that.

The owner ticks the days a payment covers. Such a day then shows as PAID on the
worker's calendar; a worked day with nothing against it shows as PAYMENT PENDING.

ONE RULE KEEPS THIS SAFE: a day is paid only because money from a recorded payment has
been put against it. There is no separate "paid" tick that could say one thing while
the payments say another. What a worker has earned, has been paid and is still owed is
worked out, as it always was, from the days and the payments themselves
(services/totals.py). This module only says which days the money is FOR, so nothing
here can change a balance, and the two views always agree:

    balance owed = pay of worked days not yet covered - money paid that is not against any day

How money is put against days (cover):
  * each ticked day takes what it still needs from the payment, oldest day first;
  * if the payment runs out, money paid earlier that is not against any day is used as
    well (an advance, say), oldest payment first;
  * if there is still not enough, the last day is PART PAID and stays pending;
  * money left over is simply not against a day yet. The worker is paid ahead by it, or
    it can be put against days later.

What undoes it:
  * voiding or deleting a payment takes its money off its days: they are pending again;
  * a day that is deleted, or put back to planned, lets go of the money that paid it.
    The money stays recorded as paid to the worker;
  * a day cut from a full day to a half keeps only as much as its new pay.
"""
from __future__ import annotations

import calendar as month_calendar
from dataclasses import dataclass, field
from datetime import date, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, joinedload

from ..models import PaymentDay, WorkDay, WorkerPayment
from ..money import format_cents

MAX_LISTED = 300  # the most days offered for ticking on one form


def _short(day: date) -> str:
    return f"{day:%b} {day.day}"


def span_text(days: list[date]) -> str:
    """'Dec 7', or '5 days, Dec 7 to Dec 11'."""
    if not days:
        return ""
    if len(days) == 1:
        return _short(days[0])
    return f"{len(days)} days, {_short(min(days))} to {_short(max(days))}"


# ---------- what is against what ----------

def covered(db: Session, worker_id: int) -> dict[int, int]:
    """For each of the worker's days: the money put against it, in cents."""
    rows = db.execute(
        select(PaymentDay.work_day_id, func.sum(PaymentDay.amount_cents))
        .join(WorkDay, WorkDay.id == PaymentDay.work_day_id)
        .where(WorkDay.worker_id == worker_id)
        .group_by(PaymentDay.work_day_id)
    )
    return {day_id: int(cents) for day_id, cents in rows}


def used(db: Session, worker_id: int) -> dict[int, int]:
    """For each of the worker's payments: how much of it is against days."""
    rows = db.execute(
        select(PaymentDay.payment_id, func.sum(PaymentDay.amount_cents))
        .join(WorkerPayment, WorkerPayment.id == PaymentDay.payment_id)
        .where(WorkerPayment.worker_id == worker_id)
        .group_by(PaymentDay.payment_id)
    )
    return {payment_id: int(cents) for payment_id, cents in rows}


def days_of(db: Session, payment: WorkerPayment) -> list[tuple[WorkDay, int]]:
    """The days a payment is against, oldest first, each with the money on it."""
    rows = db.execute(
        select(WorkDay, PaymentDay.amount_cents)
        .join(PaymentDay, PaymentDay.work_day_id == WorkDay.id)
        .where(PaymentDay.payment_id == payment.id)
        .options(joinedload(WorkDay.project))
        .order_by(WorkDay.date, WorkDay.id)
    )
    return [(day, int(cents)) for day, cents in rows]


def payments_by_day(db: Session, worker_id: int) -> dict[int, list[tuple[WorkerPayment, int]]]:
    """For each day: the payments that paid it, oldest first, each with its share."""
    rows = db.execute(
        select(PaymentDay.work_day_id, WorkerPayment, PaymentDay.amount_cents)
        .join(WorkerPayment, WorkerPayment.id == PaymentDay.payment_id)
        .where(WorkerPayment.worker_id == worker_id)
        .order_by(WorkerPayment.date, WorkerPayment.id)
    )
    out: dict[int, list[tuple[WorkerPayment, int]]] = {}
    for day_id, payment, cents in rows:
        out.setdefault(day_id, []).append((payment, int(cents)))
    return out


def days_by_payment(db: Session, worker_id: int) -> dict[int, list[date]]:
    """For each payment: the dates it is against, oldest first."""
    rows = db.execute(
        select(PaymentDay.payment_id, WorkDay.date)
        .join(WorkDay, WorkDay.id == PaymentDay.work_day_id)
        .where(WorkDay.worker_id == worker_id)
        .order_by(WorkDay.date, WorkDay.id)
    )
    out: dict[int, list[date]] = {}
    for payment_id, day in rows:
        out.setdefault(payment_id, []).append(day)
    return out


def against_day(db: Session, day_id: int) -> int:
    """The money put against one day."""
    return int(db.scalar(
        select(func.coalesce(func.sum(PaymentDay.amount_cents), 0)).where(PaymentDay.work_day_id == day_id)
    ))


def with_money(db: Session, day_ids: list[int]) -> set[int]:
    """Which of these days have any money against them."""
    if not day_ids:
        return set()
    return set(db.scalars(select(PaymentDay.work_day_id).where(PaymentDay.work_day_id.in_(day_ids)).distinct()))


def loose(db: Session, worker_id: int, skip_id: int | None = None) -> list[list]:
    """Payments with money not against any day, oldest first: [payment, cents left]."""
    taken = used(db, worker_id)
    payments = db.scalars(
        select(WorkerPayment)
        .where(WorkerPayment.worker_id == worker_id, WorkerPayment.voided_at.is_(None))
        .order_by(WorkerPayment.date, WorkerPayment.id)
    )
    return [
        [payment, payment.amount_cents - taken.get(payment.id, 0)]
        for payment in payments
        if payment.id != skip_id and payment.amount_cents - taken.get(payment.id, 0) > 0
    ]


def loose_cents(db: Session, worker_id: int) -> int:
    """Money paid to the worker that is not against any day."""
    return sum(left for _payment, left in loose(db, worker_id))


def open_days(db: Session, worker_id: int, payment: WorkerPayment | None = None) -> list[dict]:
    """The worked days a payment can be ticked against, oldest first.

    For a new payment: every worked day not yet paid in full. For a payment being
    changed: those, and the days it is against now (ticked).
    """
    against = covered(db, worker_id)
    mine = {day.id: cents for day, cents in days_of(db, payment)} if payment is not None else {}
    days = db.scalars(
        select(WorkDay)
        .where(WorkDay.worker_id == worker_id, WorkDay.status == "worked")
        .options(joinedload(WorkDay.project))
        .order_by(WorkDay.date, WorkDay.id)
    )
    out = []
    for day in days:
        others = against.get(day.id, 0) - mine.get(day.id, 0)
        if others >= day.pay_cents and day.id not in mine:
            continue  # paid in full by other payments
        out.append({"day": day, "others": others, "left": max(day.pay_cents - others, 0), "ticked": day.id in mine})
    return out[:MAX_LISTED]


def ticked_ids(f: dict[str, str]) -> list[int]:
    """The days ticked on a payment form: its day_<id> boxes."""
    return [int(key[4:]) for key in f if key.startswith("day_") and key[4:].isdigit() and f[key]]


# ---------- putting money against days ----------

@dataclass
class Outcome:
    """What putting money against days came to, for telling the owner."""

    full: list[WorkDay] = field(default_factory=list)  # now paid in full
    part: list[tuple[WorkDay, int]] = field(default_factory=list)  # still short: (day, cents against it)
    left_cents: int = 0  # of the money used, what is not against any day
    earlier_cents: int = 0  # taken from money paid earlier

    def text(self) -> str:
        """One or two sentences, or nothing when no day was involved and nothing is left."""
        parts = []
        if self.full:
            dates = [day.date for day in self.full]
            when = _short(dates[0]) if len(dates) == 1 else f"{_short(min(dates))} to {_short(max(dates))}"
            parts.append(f"{len(dates)} day{'s' if len(dates) != 1 else ''} marked paid ({when}).")
        for day, cents in self.part:
            parts.append(
                f"{_short(day.date)} is part paid: {format_cents(cents)} of {format_cents(day.pay_cents)}, "
                "so it stays payment pending."
            )
        if self.earlier_cents:
            parts.append(f"{format_cents(self.earlier_cents)} paid earlier and not against a day was used as well.")
        if self.left_cents:
            parts.append(f"{format_cents(self.left_cents)} of this payment is not against any day.")
        return " ".join(parts)


def _put(db: Session, rows: dict[tuple[int, int], PaymentDay], payment_id: int, day_id: int, cents: int) -> None:
    row = rows.get((payment_id, day_id))
    if row is None:
        row = rows[(payment_id, day_id)] = PaymentDay(payment_id=payment_id, work_day_id=day_id, amount_cents=cents)
        db.add(row)
    else:
        row.amount_cents += cents


def _rows(db: Session, worker_id: int) -> dict[tuple[int, int], PaymentDay]:
    found = db.scalars(
        select(PaymentDay)
        .join(WorkDay, WorkDay.id == PaymentDay.work_day_id)
        .where(WorkDay.worker_id == worker_id)
    )
    return {(row.payment_id, row.work_day_id): row for row in found}


def _fill(db: Session, worker_id: int, days: list[WorkDay], first: list | None, pool: list[list]) -> Outcome:
    """Give each day what it still needs: from `first` (a payment and what is left of
    it) if given, then from the pool of earlier money, oldest first."""
    outcome = Outcome()
    against = covered(db, worker_id)
    rows = _rows(db, worker_id)
    for day in days:
        need = day.pay_cents - against.get(day.id, 0)
        if need <= 0:
            continue  # already paid in full
        if first is not None and first[1] > 0:
            take = min(need, first[1])
            _put(db, rows, first[0].id, day.id, take)
            first[1] -= take
            need -= take
        for entry in pool:
            if need == 0:
                break
            if entry[1] <= 0:
                continue
            take = min(need, entry[1])
            _put(db, rows, entry[0].id, day.id, take)
            entry[1] -= take
            need -= take
            if first is not None:
                outcome.earlier_cents += take
        if need == 0:
            outcome.full.append(day)
        elif need < day.pay_cents:
            outcome.part.append((day, day.pay_cents - need))
    db.flush()
    return outcome


def _worked(db: Session, worker_id: int, day_ids: list[int]) -> list[WorkDay]:
    if not day_ids:
        return []
    return list(db.scalars(
        select(WorkDay)
        .where(WorkDay.worker_id == worker_id, WorkDay.status == "worked", WorkDay.id.in_(day_ids))
        .order_by(WorkDay.date, WorkDay.id)
    ))


def cover(db: Session, payment: WorkerPayment, day_ids: list[int]) -> Outcome:
    """Put a payment against exactly the days ticked, replacing whatever it was against."""
    db.flush()
    db.execute(delete(PaymentDay).where(PaymentDay.payment_id == payment.id))
    db.expire_all()
    if payment.voided_at is not None:
        return Outcome()
    first = [payment, payment.amount_cents]
    days = _worked(db, payment.worker_id, day_ids)
    outcome = _fill(db, payment.worker_id, days, first, loose(db, payment.worker_id, skip_id=payment.id) if days else [])
    outcome.left_cents = first[1]
    return outcome


def fit(db: Session, payment: WorkerPayment) -> int:
    """After a payment's amount went down: take it off its latest days until what is
    against days is no more than the payment. Returns the cents taken off."""
    db.flush()
    rows = db.scalars(
        select(PaymentDay)
        .join(WorkDay, WorkDay.id == PaymentDay.work_day_id)
        .where(PaymentDay.payment_id == payment.id)
        .order_by(WorkDay.date.desc(), WorkDay.id.desc())
    ).all()
    over = sum(row.amount_cents for row in rows) - payment.amount_cents
    taken = 0
    for row in rows:
        if over <= 0:
            break
        cut = min(over, row.amount_cents)
        if cut == row.amount_cents:
            db.delete(row)
        else:
            row.amount_cents -= cut
        over -= cut
        taken += cut
    db.flush()
    return taken


def release_payment(db: Session, payment: WorkerPayment) -> list[date]:
    """Take a payment off every day it was against (it is being voided). Returns the dates."""
    dates = [day.date for day, _cents in days_of(db, payment)]
    db.execute(delete(PaymentDay).where(PaymentDay.payment_id == payment.id))
    db.expire_all()
    return dates


def after_day_change(db: Session, day: WorkDay) -> None:
    """Keep the money against a day in step with the day itself. A day that is no longer
    a worked day lets go of all of it; a day whose pay went down keeps only its new pay.
    The money stays recorded as paid to the worker either way."""
    db.flush()
    rows = db.execute(
        select(PaymentDay)
        .join(WorkerPayment, WorkerPayment.id == PaymentDay.payment_id)
        .where(PaymentDay.work_day_id == day.id)
        .order_by(WorkerPayment.date.desc(), WorkerPayment.id.desc())
    ).scalars().all()
    if not rows:
        return
    pay = day.pay_cents if day.status == "worked" else 0
    over = sum(row.amount_cents for row in rows) - (pay or 0)
    for row in rows:
        if over <= 0:
            break
        cut = min(over, row.amount_cents)
        if cut == row.amount_cents:
            db.delete(row)
        else:
            row.amount_cents -= cut
        over -= cut
    db.flush()


def spread(db: Session, worker_id: int) -> Outcome:
    """Put money that is not against any day onto the oldest days still waiting."""
    days = [entry["day"] for entry in open_days(db, worker_id)]
    pool = loose(db, worker_id)
    outcome = _fill(db, worker_id, days, None, pool)
    outcome.left_cents = sum(left for _payment, left in pool)
    return outcome


# ---------- the calendar ----------

STATES = {
    "planned": "Scheduled",
    "pending": "Payment pending",
    "paid": "Paid",
    "absent": "Absent",
}


def state_of(day: WorkDay, against: int) -> str:
    """'planned', 'absent', 'paid' or 'pending' (worked, and not paid in full)."""
    if day.status != "worked":
        return day.status
    return "paid" if against >= day.pay_cents else "pending"


def parse_month(text: str | None, today: date) -> date:
    """'2026-12' -> Dec 1, 2026. Anything else gives this month."""
    try:
        year, month = (text or "").split("-")
        first = date(int(year), int(month), 1)
    except ValueError:
        return today.replace(day=1)
    return first if 2000 <= first.year <= 2100 else today.replace(day=1)


def month_view(db: Session, worker_id: int, first: date, today: date, chosen: date | None = None) -> dict:
    """One month of a worker's calendar: the weeks (Monday first), each date with its
    state and length, the month's totals, and the entries of the chosen date."""
    last = first.replace(day=month_calendar.monthrange(first.year, first.month)[1])
    entries = db.scalars(
        select(WorkDay)
        .where(WorkDay.worker_id == worker_id, WorkDay.date >= first, WorkDay.date <= last)
        .options(joinedload(WorkDay.project))
        .order_by(WorkDay.date, WorkDay.id)
    ).all()
    against = covered(db, worker_id)
    by_date: dict[date, list[WorkDay]] = {}
    for entry in entries:
        by_date.setdefault(entry.date, []).append(entry)

    def cell(day: date) -> dict:
        here = by_date.get(day, [])
        states = [state_of(entry, against.get(entry.id, 0)) for entry in here]
        # What the date as a whole shows: money still pending comes first, because
        # that is what the owner needs to see; then paid, then planned, then absent.
        shown = next((s for s in ("pending", "paid", "planned", "absent") if s in states), "")
        counted = [e for e in here if e.status == ("worked" if shown in ("pending", "paid") else shown)]
        halves = sum(entry.half_days for entry in counted)
        label = "" if not shown else "Absent" if shown == "absent" else "Half" if halves == 1 else "Full"
        return {
            "date": day, "state": shown, "label": label, "today": day == today, "chosen": day == chosen,
            "name": STATES.get(shown, "Nothing scheduled"),
        }

    weeks, week = [], [None] * first.weekday()
    day = first
    while day <= last:
        week.append(cell(day))
        if len(week) == 7:
            weeks.append(week)
            week = []
        day += timedelta(days=1)
    if week:
        weeks.append(week + [None] * (7 - len(week)))

    worked = [entry for entry in entries if entry.status == "worked"]
    earned = sum(entry.pay_cents for entry in worked)
    paid = sum(min(against.get(entry.id, 0), entry.pay_cents) for entry in worked)
    previous = (first - timedelta(days=1)).replace(day=1)
    following = (last + timedelta(days=1))
    return {
        "first": first,
        "title": f"{first:%B} {first.year}",
        "weeks": weeks,
        "prev": f"{previous.year}-{previous.month:02d}",
        "next": f"{following.year}-{following.month:02d}",
        "key": f"{first.year}-{first.month:02d}",
        "worked_days": sum(entry.half_days for entry in worked) / 2,
        "planned_days": sum(entry.half_days for entry in entries if entry.status == "planned") / 2,
        "earned": earned,
        "paid": paid,
        "pending": earned - paid,
    }


def day_detail(db: Session, worker_id: int, day: date) -> list[dict]:
    """Everything on one date for the panel under the calendar."""
    entries = db.scalars(
        select(WorkDay)
        .where(WorkDay.worker_id == worker_id, WorkDay.date == day)
        .options(joinedload(WorkDay.project))
        .order_by(WorkDay.id)
    ).all()
    against = covered(db, worker_id)
    paid_by = payments_by_day(db, worker_id)
    return [
        {
            "day": entry,
            "state": state_of(entry, against.get(entry.id, 0)),
            "against": against.get(entry.id, 0),
            "payments": paid_by.get(entry.id, []),
        }
        for entry in entries
    ]
