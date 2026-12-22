"""A worker's calendar: scheduled, worked and paid days. A day is paid because the owner
ticked it on a payment, and ticking days never changes what anybody is owed."""
from __future__ import annotations

import re
from datetime import date, timedelta

from sqlalchemy import func, select

from app.models import AuditLog, PaymentDay, Project, WorkDay, Worker, WorkerPayment
from app.services import paydays
from app.services.schedule import plan_day, set_day
from app.services.totals import project_totals, worker_balances
from app.util import today

TODAY = today("America/Toronto")
# A month that is wholly in the past, so every day in it can be confirmed.
MONTH = (TODAY.replace(day=1) - timedelta(days=1)).replace(day=1)
KEY = f"{MONTH.year}-{MONTH.month:02d}"


def on(n: int) -> date:
    """The nth day of that month."""
    return MONTH.replace(day=n)


def count(db, model) -> int:
    return db.scalar(select(func.count()).select_from(model))


def sam(owner, db, rate: str = "200") -> Worker:
    owner.post("/workers", {"name": "Sam Ortiz", "day_rate": rate})
    return db.scalar(select(Worker))


def worked(db, worker, day: date, half: bool = False, project_id: int | None = None) -> WorkDay:
    entry = plan_day(db, worker, project_id, day)
    set_day(db, entry, "worked", 1 if half else 2)
    db.commit()
    return entry


def pay(owner, worker, amount: str, *days: WorkDay, when: date = TODAY):
    form = {"date": when.isoformat(), "amount": amount, "method": "cash"}
    form.update({f"day_{day.id}": "1" for day in days})
    return owner.post(f"/workers/{worker.id}/payments", form)


def agrees(db, worker) -> dict:
    """What is owed, worked out the usual way, matches what the calendar shows:
    pay still pending on worked days, less money paid that is not against any day."""
    db.expire_all()
    balance = worker_balances(db)[worker.id]
    against = paydays.covered(db, worker.id)
    days = db.scalars(select(WorkDay).where(WorkDay.worker_id == worker.id, WorkDay.status == "worked")).all()
    pending = sum(day.pay_cents - against.get(day.id, 0) for day in days)
    assert all(0 <= against.get(day.id, 0) <= day.pay_cents for day in days)        # never more than a day pays
    assert set(against) <= {day.id for day in days}                                 # only worked days
    used = paydays.used(db, worker.id)
    for payment in db.scalars(select(WorkerPayment).where(WorkerPayment.worker_id == worker.id)):
        assert used.get(payment.id, 0) <= (0 if payment.voided_at else payment.amount_cents)   # never more than was paid
    assert balance["balance"] == pending - paydays.loose_cents(db, worker.id)
    return balance


def cell(page: str, day: date) -> str:
    """The state a date shows on the calendar: 'paid', 'pending', 'planned', 'absent' or ''."""
    found = re.search(r'<td class="([^"]*)">\s*<a href="/workers/\d+\?month=[\d-]+&amp;day=' + day.isoformat(), page)
    assert found, f"{day} is not on the calendar"
    state = re.search(r"cal-(paid|pending|planned|absent)", found.group(1))
    return state.group(1) if state else ""


def test_ticked_days_turn_paid_and_the_balance_still_adds_up(owner, db):
    worker = sam(owner, db)
    d1, d2, d3 = (worked(db, worker, on(n)) for n in (7, 8, 9))
    url = f"/workers/{worker.id}?month={KEY}"

    # Three worked days wait for payment, and the payment form offers them to tick.
    page = owner.get(url).text
    assert [cell(page, day.date) for day in (d1, d2, d3)] == ["pending"] * 3
    for day in (d1, d2, d3):
        assert f'name="day_{day.id}" value="1" data-cents="20000"' in page
    assert "Days this payment is for" in page and "Days ticked: {days_ticked}" in page

    done = pay(owner, worker, "400", d1, d2)
    assert "Payment to worker recorded." in done.text and "2 days marked paid" in done.text
    rows = db.scalars(select(PaymentDay).order_by(PaymentDay.work_day_id)).all()
    assert [(row.work_day_id, row.amount_cents) for row in rows] == [(d1.id, 20000), (d2.id, 20000)]

    page = owner.get(url).text
    assert [cell(page, day.date) for day in (d1, d2, d3)] == ["paid", "paid", "pending"]
    # Under the payment: the days it is for. Only the unpaid day is still offered.
    assert f"For 2 days, {MONTH:%b} 7 to {MONTH:%b} 8" in page
    assert f'name="day_{d3.id}"' in page and f'name="day_{d1.id}"' not in page
    assert '<span class="tag cal-paid">Paid</span>' in page and '<span class="tag cal-pending">Pending</span>' in page

    # Ticking days said what the money was for. It changed nothing anybody is owed.
    balance = agrees(db, worker)
    assert (balance["earned"], balance["paid"], balance["balance"]) == (60000, 40000, 20000)

    # A payment with nothing ticked is still recorded, and says no day was marked.
    plain = pay(owner, worker, "50")
    assert "No days were ticked, so no day is marked paid by it." in plain.text
    assert agrees(db, worker)["balance"] == 15000 and paydays.loose_cents(db, worker.id) == 5000
    assert "$50.00</b> already paid to Sam Ortiz is not against any day" in owner.get(url).text


def test_an_advance_is_used_later_and_a_short_payment_leaves_a_day_part_paid(owner, db):
    worker = sam(owner, db)
    advance = pay(owner, worker, "150", when=on(1))                     # before any day is worked
    assert "No days were ticked" not in advance.text                    # there was no day to tick
    assert agrees(db, worker)["balance"] == -15000
    assert "No worked day is waiting for payment" in owner.get(f"/workers/{worker.id}").text

    week = [worked(db, worker, on(n)) for n in (7, 8, 9, 10, 11)]       # 5 x $200 = $1,000
    done = pay(owner, worker, "850", *week)
    assert "5 days marked paid" in done.text
    assert "$150.00 paid earlier and not against a day was used as well" in done.text
    page = owner.get(f"/workers/{worker.id}?month={KEY}").text
    assert [cell(page, day.date) for day in week] == ["paid"] * 5
    assert agrees(db, worker)["balance"] == 0 and paydays.loose_cents(db, worker.id) == 0

    # A payment that does not cover the day ticked: the day is part paid, and stays pending.
    extra = worked(db, worker, on(14))
    short = pay(owner, worker, "120", extra)
    assert f"{MONTH:%b} 14 is part paid: $120.00 of $200.00, so it stays payment pending." in short.text
    page = owner.get(f"/workers/{worker.id}?month={KEY}&day={on(14).isoformat()}").text
    assert cell(page, on(14)) == "pending" and "Part paid: $120.00 of $200.00" in page
    assert f'name="day_{extra.id}" value="1" data-cents="8000"' in page          # what it still needs
    assert agrees(db, worker)["balance"] == 8000

    # The rest of it, on another payment.
    rest = pay(owner, worker, "80", extra)
    assert "1 day marked paid" in rest.text
    assert cell(owner.get(f"/workers/{worker.id}?month={KEY}").text, on(14)) == "paid"
    assert agrees(db, worker)["balance"] == 0

    # Paying more than the days ticked leaves the rest not against any day.
    last = worked(db, worker, on(15))
    over = pay(owner, worker, "260", last)
    assert "1 day marked paid" in over.text and "$60.00 of this payment is not against any day." in over.text
    assert agrees(db, worker)["balance"] == -6000


def test_voiding_or_deleting_a_payment_puts_its_days_back_to_pending(owner, db):
    worker = sam(owner, db)
    d1, d2 = worked(db, worker, on(7)), worked(db, worker, on(8))
    url = f"/workers/{worker.id}?month={KEY}"
    pay(owner, worker, "400", d1, d2)
    payment = db.scalar(select(WorkerPayment))
    # The alerts for Void and Delete say what happens to the days.
    assert f"The days it paid (2 days, {MONTH:%b} 7 to {MONTH:%b} 8) go back to payment pending." in owner.get(url).text

    voided = owner.post(f"/worker-payments/{payment.id}/void", {"reason": "Cheque bounced"})
    assert "Payment voided." in voided.text and "are payment pending again" in voided.text
    assert count(db, PaymentDay) == 0
    page = owner.get(url).text
    assert [cell(page, on(7)), cell(page, on(8))] == ["pending", "pending"]
    assert agrees(db, worker)["balance"] == 40000

    # Paid again, then that payment deleted: its days go back the same way.
    pay(owner, worker, "400", d1, d2)
    second = db.scalar(select(WorkerPayment).where(WorkerPayment.voided_at.is_(None)))
    assert count(db, PaymentDay) == 2
    gone = owner.post(f"/worker-payments/{second.id}/delete", {"reason": "Entered twice"})
    assert "Payment of $400.00 deleted" in gone.text and "are payment pending again" in gone.text
    assert count(db, PaymentDay) == 0
    line = db.scalars(select(AuditLog).where(AuditLog.action == "delete").order_by(AuditLog.id)).all()[-1]
    assert line.entity == "worker_payments" and "was for 2 days" in line.summary
    assert agrees(db, worker)["balance"] == 40000


def test_changing_a_paid_day_lets_go_of_the_money_and_keeps_it_paid_to_the_worker(owner, db):
    worker = sam(owner, db)
    day = worked(db, worker, on(7))
    pay(owner, worker, "200", day)
    assert agrees(db, worker)["balance"] == 0
    # The schedule warns before a paid day is changed.
    assert "A payment is against this day." in owner.get(f"/schedule?week={on(7).isoformat()}").text

    # Cut to a half day: it keeps what a half day pays, and the rest is not against a day.
    owner.post(f"/schedule/day/{day.id}", {"action": "half"})
    assert db.scalar(select(PaymentDay.amount_cents)) == 10000
    balance = agrees(db, worker)
    assert (balance["earned"], balance["paid"], balance["balance"]) == (10000, 20000, -10000)
    assert cell(owner.get(f"/workers/{worker.id}?month={KEY}").text, on(7)) == "paid"

    # Put back to planned: it lets go of all of it. The $200 is still paid to Sam.
    owner.post(f"/schedule/day/{day.id}", {"action": "undo"})
    assert count(db, PaymentDay) == 0
    balance = agrees(db, worker)
    assert (balance["paid"], balance["balance"]) == (20000, -20000)
    assert cell(owner.get(f"/workers/{worker.id}?month={KEY}").text, on(7)) == "planned"

    # Confirmed again, it waits for payment: nothing marks it paid behind the owner's back.
    owner.post(f"/schedule/day/{day.id}", {"action": "full"})
    page = owner.get(f"/workers/{worker.id}?month={KEY}").text
    assert cell(page, on(7)) == "pending" and "Put it against the oldest unpaid days" in page
    # The owner puts the money already paid against it, with one button.
    done = owner.post(f"/workers/{worker.id}/cover-oldest")
    assert "was put against the oldest days" in done.text and "1 day marked paid" in done.text
    assert cell(owner.get(f"/workers/{worker.id}?month={KEY}").text, on(7)) == "paid"
    assert agrees(db, worker)["balance"] == 0
    assert "nothing to put against a day" in owner.post(f"/workers/{worker.id}/cover-oldest").text

    # Deleting the paid day: the alert says where its money goes, and the history keeps it.
    assert "that $200.00 stays recorded as paid to Sam Ortiz" in owner.get(f"/workers/{worker.id}").text
    gone = owner.post(f"/schedule/day/{day.id}", {"action": "delete", "reason": "Wrong worker", "next": f"/workers/{worker.id}"})
    assert "stays recorded as paid, and is not against any day now" in gone.text
    assert count(db, PaymentDay) == 0 and count(db, WorkDay) == 0
    line = db.scalars(select(AuditLog).where(AuditLog.action == "delete").order_by(AuditLog.id)).all()[-1]
    assert "was marked paid ($200.00)" in line.summary
    assert agrees(db, worker)["balance"] == -20000


def test_the_days_of_a_payment_can_be_changed_without_a_reason(owner, db):
    worker = sam(owner, db)
    d1, d2, d3 = (worked(db, worker, on(n)) for n in (7, 8, 9))
    pay(owner, worker, "400", d1, d2)
    payment = db.scalar(select(WorkerPayment))
    edit = f"/worker-payments/{payment.id}/edit"
    same = {"amount": "400", "date": TODAY.isoformat(), "method": "cash", "note": "", "days_shown": "1"}

    # The change page lists the days: the two it is for are ticked, the unpaid one is not.
    page = owner.get(edit).text
    assert 'name="days_shown" value="1"' in page
    for day, ticked in ((d1, True), (d2, True), (d3, False)):
        assert f'name="day_{day.id}" value="1" data-cents="20000" {"checked" if ticked else ""}>' in page

    # Move it from the first day to the third. No money changes, so no reason is asked for.
    moved = owner.post(edit, {**same, f"day_{d2.id}": "1", f"day_{d3.id}": "1"})
    assert "The days this payment is for were changed." in moved.text and "2 days marked paid" in moved.text
    page = owner.get(f"/workers/{worker.id}?month={KEY}").text
    assert [cell(page, day.date) for day in (d1, d2, d3)] == ["pending", "paid", "paid"]
    assert agrees(db, worker)["balance"] == 20000

    # Saving it again as it is changes nothing.
    again = owner.post(edit, {**same, f"day_{d2.id}": "1", f"day_{d3.id}": "1"})
    assert "Nothing was changed." in again.text

    # A new amount still needs a reason, and what was ticked comes back with the mistake.
    refused = owner.post(edit, {**same, "amount": "200", f"day_{d3.id}": "1"})
    assert refused.status_code == 400 and "Say why the payment is being changed" in refused.text
    assert f'name="day_{d3.id}" value="1" data-cents="20000" checked>' in refused.text
    assert f'name="day_{d2.id}" value="1" data-cents="20000" >' in refused.text
    db.expire_all()
    assert payment.amount_cents == 40000 and count(db, PaymentDay) == 2

    # A smaller amount covers fewer days: the money comes off the latest day first.
    cut = owner.post(edit, {"amount": "200", "date": TODAY.isoformat(), "method": "cash", "reason": "Paid half"})
    assert "Payment changed." in cut.text and "no longer covers every day" in cut.text
    page = owner.get(f"/workers/{worker.id}?month={KEY}").text
    assert [cell(page, day.date) for day in (d1, d2, d3)] == ["pending", "paid", "pending"]
    assert agrees(db, worker)["balance"] == 40000

    # Unticking everything leaves the payment recorded, against no day.
    cleared = owner.post(edit, {**same, "amount": "200"})
    assert "It is not against any day now." in cleared.text
    assert count(db, PaymentDay) == 0 and agrees(db, worker)["balance"] == 40000


def test_money_paid_before_can_be_put_against_the_oldest_days(owner, db):
    """Payments recorded without days (every payment made before this existed) are put
    against days by the owner, oldest day first."""
    worker = sam(owner, db)
    d1, d2, d3 = (worked(db, worker, on(n)) for n in (7, 8, 9))
    pay(owner, worker, "300")
    pay(owner, worker, "200")
    page = owner.get(f"/workers/{worker.id}?month={KEY}").text
    assert [cell(page, day.date) for day in (d1, d2, d3)] == ["pending"] * 3
    assert "$500.00</b> already paid to Sam Ortiz is not against any day" in page

    done = owner.post(f"/workers/{worker.id}/cover-oldest")
    assert "2 days marked paid" in done.text and "is part paid: $100.00 of $200.00" in done.text
    page = owner.get(f"/workers/{worker.id}?month={KEY}").text
    assert [cell(page, day.date) for day in (d1, d2, d3)] == ["paid", "paid", "pending"]
    # The first payment went to the first day and half of the second; the second finished it.
    first, second = db.scalars(select(WorkerPayment).order_by(WorkerPayment.id)).all()
    assert paydays.used(db, worker.id) == {first.id: 30000, second.id: 20000}
    assert agrees(db, worker)["balance"] == 10000 and paydays.loose_cents(db, worker.id) == 0
    assert "already paid to Sam Ortiz is not against any day" not in page


def test_the_calendar_shows_scheduled_worked_and_paid_days(owner, db):
    worker = sam(owner, db)
    owner.post("/projects/other/new", {"project_name": "Cedar deck", "price": "9000"})
    project = db.scalar(select(Project))
    paid = worked(db, worker, on(7), project_id=project.id)
    worked(db, worker, on(8))                                           # worked, not paid
    absent = plan_day(db, worker, None, on(9))
    set_day(db, absent, "absent", 2)
    plan_day(db, worker, None, on(10))                                  # scheduled, never confirmed
    # Two half days on one date: one gets paid, the other does not.
    morning = worked(db, worker, on(14), half=True)
    worked(db, worker, on(14), half=True)
    db.commit()
    pay(owner, worker, "300", paid, morning)
    before = project_totals(db)

    page = owner.get(f"/workers/{worker.id}?month={KEY}").text
    assert f"<strong>{MONTH:%B} {MONTH.year}</strong>" in page
    assert [cell(page, on(n)) for n in (7, 8, 9, 10, 14, 15)] == ["paid", "pending", "absent", "planned", "pending", ""]
    for name in ("Scheduled", "Payment pending", "Paid", "Absent"):
        assert f"</span>{name}</li>" in page                            # the legend names every colour
    # Each date says its state in words as well, for a screen reader.
    assert re.search(r'aria-label="[^"]*%d, %d: Paid, full day"' % (7, MONTH.year), page)
    assert "<b>3 days</b> worked, <b>$600.00</b> earned" in page
    assert "<b>$300.00</b> paid, <b>$300.00</b> payment pending" in page and "<b>1 day</b> scheduled" in page
    # The arrows go to the months either side.
    before_month = (MONTH - timedelta(days=1))
    assert f'?month={before_month.year}-{before_month.month:02d}#calendar' in page
    assert f'?month={TODAY.year}-{TODAY.month:02d}#calendar' in page

    # Tapping a date lists what was on it.
    day = owner.get(f"/workers/{worker.id}?month={KEY}&day={on(7).isoformat()}").text
    assert 'id="day"' in day and "$200.00 from the" in day and "payment of" in day
    assert "Cedar deck" in day.split('id="day"')[1]
    halves = owner.get(f"/workers/{worker.id}?day={on(14).isoformat()}").text      # a date alone opens its month
    assert f"<strong>{MONTH:%B} {MONTH.year}</strong>" in halves
    detail = halves.split('id="day"')[1].split("</ul>")[0]
    assert detail.count("Half day") == 2 and "Paid</span>" in detail and "Payment pending</span>" in detail
    assert "Nothing is scheduled for Sam Ortiz on this day." in owner.get(
        f"/workers/{worker.id}?month={KEY}&day={on(20).isoformat()}").text

    # A month that cannot be read shows this month, and looking changes nothing.
    assert f"<strong>{TODAY:%B} {TODAY.year}</strong>" in owner.get(f"/workers/{worker.id}?month=soon&day=never").text
    assert project_totals(db) == before
    assert agrees(db, worker)["balance"] == 30000


def test_a_payment_is_only_ever_put_against_that_workers_own_worked_days(owner, db):
    worker = sam(owner, db)
    owner.post("/workers", {"name": "Luis Mendez", "day_rate": "180"})
    luis = db.scalar(select(Worker).where(Worker.name == "Luis Mendez"))
    his = worked(db, luis, on(7))
    planned = plan_day(db, worker, None, on(8))
    db.commit()
    mine = worked(db, worker, on(9))

    # A form tampered with to tick another worker's day, a planned day and a day that does not exist.
    done = owner.post(f"/workers/{worker.id}/payments", {
        "date": TODAY.isoformat(), "amount": "500", "method": "cash", f"day_{his.id}": "1", f"day_{planned.id}": "1",
        "day_99999": "1", f"day_{mine.id}": "1",
    })
    assert "1 day marked paid" in done.text
    assert [(row.work_day_id, row.amount_cents) for row in db.scalars(select(PaymentDay))] == [(mine.id, 20000)]
    assert agrees(db, worker)["balance"] == -30000 and agrees(db, luis)["balance"] == 18000
