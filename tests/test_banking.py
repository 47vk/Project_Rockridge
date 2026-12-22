"""Banking: Cash, Digital and the credit card, worked out from what is entered elsewhere.

The balances are never stored, so these tests check them against a second, separate
calculation made straight from the tables (`expected`), after every kind of change."""
from __future__ import annotations

import re
import sqlite3
from datetime import date, timedelta

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import methods, migrations
from app.cli import seed_demo_data
from app.db import get_setting, init_db, make_engine, set_setting
from app.models import (
    AuditLog,
    BankEntry,
    BankEntryEdit,
    CustomerPayment,
    Expense,
    Project,
    Supplier,
    SupplierPayment,
    Worker,
    WorkerPayment,
)
from app.services import banking
from app.util import today

TODAY = today("America/Toronto")
PAST = TODAY - timedelta(days=1)
DIGITAL = ("etransfer", "cheque", "deposit", "debit", "other")


def count(db, model) -> int:
    return db.scalar(select(func.count()).select_from(model))


def money(cents: int) -> str:
    return f"{'−' if cents < 0 else ''}${abs(cents) // 100:,}.{abs(cents) % 100:02d}"


def expected(db) -> dict[str, int]:
    """The three balances, added up a second way: plain sums over the tables."""
    start = get_setting(db, banking.START_KEY)

    def total(sql: str, *args) -> int:
        return int(db.execute(text(sql), {"start": start, **dict(zip("abcdefgh", args))}).scalar() or 0)

    live = "voided_at IS NULL AND date >= :start"
    digital = "('etransfer','cheque','deposit','debit','other')"
    moved = f"SELECT sum(amount_cents) FROM bank_entries WHERE {live} AND kind = 'move'"
    by_hand = f"SELECT sum(amount_cents) FROM bank_entries WHERE {live} AND kind = :a AND account = :b"

    def side(name: str, paid_out: str, from_clients: str) -> int:
        return (
            total(f"SELECT sum(amount_cents) FROM customer_payments WHERE {live} AND method {from_clients}")
            - total(f"SELECT sum(amount_cents) FROM worker_payments WHERE {live} AND method {paid_out}")
            - total(f"SELECT sum(amount_cents) FROM supplier_payments WHERE {live} AND method {paid_out}")
            - total(f"SELECT sum(amount_cents) FROM expenses WHERE {live} AND pay_status = 'paid' AND method {paid_out}")
            + total(by_hand, "in", name) - total(by_hand, "out", name)
            - total(moved + " AND account = :a", name) + total(moved + " AND to_account = :a", name)
        )

    return {
        "cash": side("cash", "= 'cash'", "= 'cash'"),
        "digital": side("digital", f"IN {digital}", f"IN {digital[:-1]},'card')"),
        "card": (
            total(f"SELECT sum(amount_cents) FROM expenses WHERE {live} AND pay_status = 'paid' AND method = 'credit'")
            + total(f"SELECT sum(amount_cents) FROM supplier_payments WHERE {live} AND method = 'credit'")
            - total(moved + " AND to_account = 'card'")
        ),
    }


def balances(db) -> dict[str, int]:
    """What Banking shows, checked on the way: each side's running balance has to end
    at its balance, and the two calculations have to agree to the cent."""
    db.expire_all()
    book = banking.book(db)
    shown = {name: book.balance(name) for name in banking.ACCOUNTS}
    for name, lines in book.lines.items():
        assert sum(line.cents for line in lines) == shown[name]
        running = 0
        for line in lines:
            running += line.cents
            assert line.balance == running
    assert shown == expected(db)
    return shown


def setup(owner, db) -> tuple[Project, Worker, Supplier]:
    owner.post("/projects/other/new", {"project_name": "Cedar deck", "price": "9000", "customer_name": "Jordan Avery"})
    owner.post("/workers", {"name": "Sam Ortiz", "day_rate": "200"})
    owner.post("/suppliers", {"name": "Northside Lumber"})
    return db.scalar(select(Project)), db.scalar(select(Worker)), db.scalar(select(Supplier))


def expense(owner, amount: str, method: str | None, **more):
    form = {"date": TODAY.isoformat(), "category_id": "1", "amount": amount, **more}
    if method:
        form["method"] = method
    return owner.post("/expenses", form)


def by_hand(owner, account: str, kind: str, amount: str, **more):
    form = {"kind": kind, "date": TODAY.isoformat(), "amount": amount, **more}
    return owner.post(f"/banking/{account}/entries", form)


def test_how_it_was_paid_is_required_and_split_by_kind(owner, db):
    project, worker, supplier = setup(owner, db)

    # Every form lists the ways that make sense for it, and none offers "Not set".
    new_expense = owner.get("/expenses/new").text
    for label in ("Direct deposit", "Debit card", "Credit card", "Other digital"):
        assert f">{label}</option>" in new_expense
    assert "Not set" not in new_expense and ">Card</option>" not in new_expense
    client_form = owner.get(f"/project/{project.id}/finance").text
    assert ">Card</option>" in client_form and ">Debit card</option>" not in client_form
    worker_form = owner.get(f"/workers/{worker.id}").text
    assert ">Direct deposit</option>" in worker_form and "card</option>" not in worker_form.lower()

    # Nothing is saved without it.
    assert "Choose how it was paid" in expense(owner, "50", None).text
    assert "Choose how it was paid" in owner.post(f"/project/{project.id}/payments", {"date": TODAY.isoformat(), "amount": "100"}).text
    assert "Choose how it was paid" in owner.post(f"/workers/{worker.id}/payments", {"date": TODAY.isoformat(), "amount": "100"}).text
    assert "Choose how it was paid" in owner.post(f"/suppliers/{supplier.id}/payments", {"date": TODAY.isoformat(), "amount": "100"}).text
    # A way that does not belong on a form is refused: a worker is not paid by credit card,
    # and a client does not pay by the business's debit card.
    assert "Choose how it was paid" in owner.post(f"/workers/{worker.id}/payments", {"date": TODAY.isoformat(), "amount": "100", "method": "credit"}).text
    assert "Choose how it was paid" in owner.post(f"/project/{project.id}/payments", {"date": TODAY.isoformat(), "amount": "100", "method": "debit"}).text
    assert "Choose how it was paid" in expense(owner, "50", "card").text
    assert (count(db, Expense), count(db, CustomerPayment), count(db, WorkerPayment), count(db, SupplierPayment)) == (0, 0, 0, 0)

    # An expense on account says nothing about how: no money has moved yet.
    owner.post("/expenses", {"date": TODAY.isoformat(), "category_id": "1", "amount": "999", "pay_status": "on_account",
                             "supplier_id": str(supplier.id)})
    assert db.scalar(select(Expense)).method is None and balances(db) == {"cash": 0, "digital": 0, "card": 0}


def test_cash_and_digital_follow_every_entry(owner, db):
    project, worker, supplier = setup(owner, db)
    pay = {"date": TODAY.isoformat()}

    owner.post(f"/project/{project.id}/payments", {**pay, "amount": "1000", "method": "cash", "note": "Deposit"})
    assert balances(db) == {"cash": 100000, "digital": 0, "card": 0}
    owner.post(f"/project/{project.id}/payments", {**pay, "amount": "2500", "method": "etransfer"})
    owner.post(f"/project/{project.id}/payments", {**pay, "amount": "300", "method": "card"})      # the client's own card
    assert balances(db) == {"cash": 100000, "digital": 280000, "card": 0}
    owner.post(f"/workers/{worker.id}/payments", {**pay, "amount": "300", "method": "cash"})
    owner.post(f"/workers/{worker.id}/payments", {**pay, "amount": "250", "method": "deposit"})
    assert balances(db) == {"cash": 70000, "digital": 255000, "card": 0}
    owner.post(f"/suppliers/{supplier.id}/payments", {**pay, "amount": "400", "method": "cheque"})
    expense(owner, "150", "debit", description="Screws")
    expense(owner, "50", "cash", description="Coffee for the crew")
    assert balances(db) == {"cash": 65000, "digital": 200000, "card": 0}
    # On account moves nothing; a refund in cash comes back in.
    owner.post("/expenses", {**pay, "category_id": "1", "amount": "999", "pay_status": "on_account", "supplier_id": str(supplier.id)})
    expense(owner, "20", "cash", is_return="1", description="Returned a box of screws")
    assert balances(db) == {"cash": 67000, "digital": 200000, "card": 0}
    # A credit card takes nothing from the bank: it is owed on the card.
    expense(owner, "80", "credit", description="Saw blades")
    owner.post(f"/suppliers/{supplier.id}/payments", {**pay, "amount": "120", "method": "credit"})
    assert balances(db) == {"cash": 67000, "digital": 200000, "card": 20000}

    # The Cash page: the balance, and each line saying where it came from or went.
    cash = owner.get("/banking/cash").text
    assert "Cash in hand" in cash and money(67000) in cash
    for part in ("Payment from client", "Cedar deck · Jordan Avery", "Paid to worker", "Sam Ortiz",
                 "Coffee for the crew", "Return or refund", "Deposit"):
        assert part in cash, part
    assert "Saw blades" not in cash and "Northside Lumber" not in cash and "Screws ·" not in cash
    digital = owner.get("/banking/digital").text
    for part in ("Digital balance", money(200000), "E-transfer", "Cheque", "Direct deposit", "Debit card", ">Card<",
                 "Northside Lumber", "By how it was paid"):
        assert part in digital, part
    card = owner.get("/banking/card").text
    assert "Owed on the credit card" in card and money(20000) in card and "Saw blades" in card
    landing = owner.get("/banking").text
    assert money(67000) in landing and money(200000) in landing and f"{money(20000)} owed" in landing
    home = owner.get("/").text
    assert "Cash in hand" in home and money(67000) in home

    # Changing how a saved entry was paid moves it from one side to the other.
    screws = db.scalar(select(Expense).where(Expense.description == "Screws"))
    owner.post(f"/expenses/{screws.id}", {**pay, "category_id": "1", "amount": "150", "method": "cash", "description": "Screws"})
    assert balances(db) == {"cash": 52000, "digital": 215000, "card": 20000}
    # A changed amount, a void and a delete all show at once: nothing is copied, so nothing is left behind.
    deposit = db.scalar(select(CustomerPayment).where(CustomerPayment.note == "Deposit"))
    owner.post(f"/customer-payments/{deposit.id}/edit", {**pay, "amount": "900", "method": "cash", "reason": "Counted again"})
    assert balances(db)["cash"] == 42000
    owner.post(f"/customer-payments/{deposit.id}/void", {"reason": "Cheque, not cash"})
    assert balances(db)["cash"] == -48000
    cash_wage = db.scalar(select(WorkerPayment).where(WorkerPayment.method == "cash"))
    owner.post(f"/worker-payments/{cash_wage.id}/delete", {"reason": "Entered twice"})
    assert balances(db) == {"cash": -18000, "digital": 215000, "card": 20000}


def test_deposits_withdrawals_and_moves_made_by_hand(owner, db):
    setup(owner, db)
    done = by_hand(owner, "cash", "in", "500", reason="owner", note="Float for the week")
    assert "Saved: Deposit of $500.00 into Cash, Owner put money in." in done.text
    assert balances(db) == {"cash": 50000, "digital": 0, "card": 0}

    # Cash taken to the bank is one entry that does both sides.
    moved = by_hand(owner, "cash", "move", "200", to_account="digital")
    assert "Moved to Digital" in moved.text and count(db, BankEntry) == 2
    assert balances(db) == {"cash": 30000, "digital": 20000, "card": 0}
    assert "Moved from Cash" in owner.get("/banking/digital").text

    # On Digital a deposit or withdrawal says how it went; a bill payment lowers what the card is owed.
    assert "Choose how it was paid" in by_hand(owner, "digital", "out", "35", reason="fee").text
    by_hand(owner, "digital", "out", "35", reason="fee", method="other", note="Monthly fee")
    by_hand(owner, "digital", "move", "60", to_account="card")
    assert balances(db) == {"cash": 30000, "digital": 10500, "card": -6000}
    by_hand(owner, "card", "move", "40", from_account="cash")
    assert balances(db) == {"cash": 26000, "digital": 10500, "card": -10000}
    assert "Bill paid from Cash" in owner.get("/banking/card").text

    # What is refused, each with nothing saved.
    saved = count(db, BankEntry)
    tomorrow, before = (TODAY + timedelta(days=1)).isoformat(), (TODAY - timedelta(days=3)).isoformat()
    for form, message in (
        ({"kind": "in", "amount": "10", "reason": "owner", "date": tomorrow}, "cannot be in the future"),
        ({"kind": "in", "amount": "10", "reason": "owner", "date": before}, "Banking counts entries from"),
        ({"kind": "in", "amount": "0", "reason": "owner"}, "cannot be zero"),
        ({"kind": "in", "amount": "10", "reason": "fee"}, "Choose what the money was for"),      # a fee is not a deposit
        ({"kind": "move", "amount": "10", "to_account": "cash"}, "Choose where the money is moved to"),
        ({"kind": "gift", "amount": "10"}, "Choose what kind of entry it is"),
    ):
        page = owner.post("/banking/cash/entries", {"date": TODAY.isoformat(), **form})
        assert message in page.text, message
    assert count(db, BankEntry) == saved
    # A form sent twice saves once.
    twice = {"kind": "in", "date": TODAY.isoformat(), "amount": "5", "reason": "other", "form_token": "one-token"}
    owner.post("/banking/cash/entries", twice)
    assert "already saved" in owner.post("/banking/cash/entries", twice).text and count(db, BankEntry) == saved + 1

    # Changing one: a new amount needs a reason, which is kept under it.
    entry = db.scalar(select(BankEntry).where(BankEntry.note == "Float for the week"))
    eid = entry.id
    edit = f"/bank-entries/{eid}/edit"
    page = owner.get(f"{edit}?side=cash").text
    assert "Deposit of $500.00 into Cash, Owner put money in" in page and 'name="method"' not in page
    same = {"amount": "500", "date": TODAY.isoformat(), "note": "Float for the week", "side": "cash"}
    refused = owner.post(edit, {**same, "amount": "450"})
    assert refused.status_code == 400 and "Say why the payment is being changed" in refused.text
    changed = owner.post(edit, {**same, "amount": "450", "reason": "Counted it again"})
    assert changed.url.path == "/banking/cash" and "Entry changed." in changed.text and "Counted it again" in changed.text
    assert count(db, BankEntryEdit) == 1 and balances(db)["cash"] == 21500
    assert "cannot be in the future" in owner.post(edit, {**same, "date": tomorrow, "reason": "x"}).text

    # Voided: kept on the page, crossed out, and not counted. Deleted: gone, with a line in the history.
    assert "Give a reason" in owner.post(f"/bank-entries/{eid}/void", {"side": "cash"}).text
    voided = owner.post(f"/bank-entries/{eid}/void", {"side": "cash", "reason": "Was not business money"})
    assert "Entry voided" in voided.text and "Voided entries" in voided.text and "Was not business money" in voided.text
    assert balances(db)["cash"] == -23500 and "below zero" in voided.text
    assert "A voided entry cannot be changed" in owner.post(edit, {**same, "reason": "x"}).text
    assert "Say why it is being deleted" in owner.post(f"/bank-entries/{eid}/delete", {"side": "cash"}).text
    gone = owner.post(f"/bank-entries/{eid}/delete", {"side": "cash", "reason": "Cleaning up"})
    assert "Deleted: Deposit of $450.00 into Cash, Owner put money in." in gone.text
    db.expire_all()
    assert db.get(BankEntry, eid) is None and count(db, BankEntryEdit) == 0
    line = db.scalars(select(AuditLog).where(AuditLog.action == "delete").order_by(AuditLog.id)).all()[-1]
    assert (line.entity, line.reason) == ("bank_entries", "Cleaning up") and "was void" in line.summary
    assert ">Banking entry<" in owner.get("/history").text
    # The database itself will not lose one the history does not record, or rewrite its changes.
    with pytest.raises(IntegrityError):
        db.execute(text("DELETE FROM bank_entries"))
    db.rollback()
    assert balances(db) == expected(db)


def test_cash_below_zero_is_saved_and_said(owner, db):
    project, worker, supplier = setup(owner, db)
    # Nothing has come in, and a worker is paid in cash. It really happened, so it is saved.
    paid = owner.post(f"/workers/{worker.id}/payments", {"date": TODAY.isoformat(), "amount": "300", "method": "cash"})
    assert "Payment to worker recorded." in paid.text and "Cash in hand is now −$300.00, below zero" in paid.text
    assert count(db, WorkerPayment) == 1 and balances(db)["cash"] == -30000
    assert "below zero" in expense(owner, "40", "cash").text
    assert "below zero" in owner.post(f"/suppliers/{supplier.id}/payments", {"date": TODAY.isoformat(), "amount": "10", "method": "cash"}).text
    # A payment that is not cash says nothing about cash.
    assert "below zero" not in owner.post(f"/workers/{worker.id}/payments", {"date": TODAY.isoformat(), "amount": "5", "method": "etransfer"}).text
    for url in ("/banking", "/banking/cash"):
        assert "Cash in hand is below zero by $350.00" in owner.get(url).text
    assert "stat-alert" in owner.get("/").text
    # Entering the cash that was there puts it right, and the warning goes.
    fixed = by_hand(owner, "cash", "in", "1000", reason="owner")
    assert "below zero" not in fixed.text and balances(db)["cash"] == 65000
    assert "below zero" not in owner.get("/banking/cash").text
    # Digital below zero is expected when it starts from zero: shown plainly, with no alarm.
    assert "Below zero means more has been paid out digitally" in owner.get("/banking/digital").text


def test_banking_counts_from_its_start_date_only(owner, db):
    project, worker, supplier = setup(owner, db)
    assert get_setting(db, banking.START_KEY) == TODAY.isoformat()          # the day it was first switched on
    week_ago, month_ago = TODAY - timedelta(days=7), TODAY - timedelta(days=30)
    owner.post(f"/project/{project.id}/payments", {"date": month_ago.isoformat(), "amount": "4000", "method": "cash"})
    owner.post(f"/project/{project.id}/payments", {"date": week_ago.isoformat(), "amount": "700", "method": "cash"})
    owner.post(f"/project/{project.id}/payments", {"date": TODAY.isoformat(), "amount": "50", "method": "cash"})
    # Entered before the split existed: not said how it was paid, and "Card" without saying which.
    db.add_all([
        Expense(date=week_ago, category_id=1, amount_cents=9000, pay_status="paid", method=None, description="Old receipt"),
        Expense(date=week_ago, category_id=1, amount_cents=6000, pay_status="paid", method="card", description="Old card slip"),
        WorkerPayment(worker_id=worker.id, date=month_ago, amount_cents=5000, method=None),
    ])
    db.commit()

    # Only what is dated from the start counts. The older entries are untouched everywhere else.
    assert balances(db) == {"cash": 5000, "digital": 0, "card": 0}
    assert "Counting from <b>" in owner.get("/banking").text and "Needs sorting" not in owner.get("/banking").text
    assert money(475000) in owner.get(f"/project/{project.id}/finance").text

    # Counting from a week ago brings in that week, and shows what cannot be placed yet.
    moved = owner.post("/settings/banking", {"start": week_ago.isoformat()})
    assert "Banking now counts entries dated from" in moved.text and "Cash in hand is $750.00" in moved.text
    assert balances(db) == {"cash": 75000, "digital": 0, "card": 0}
    landing = owner.get("/banking").text
    assert "2 entries do not say how they were paid" in landing and "Old receipt" in landing and "Old card slip" in landing
    assert "2 entries do not say how they were paid" in owner.get("/banking/cash").text
    assert len(banking.book(db).unsorted) == 2

    # The owner says how each was paid, and it is counted. An old entry may otherwise keep what it had.
    receipt = db.scalar(select(Expense).where(Expense.description == "Old receipt"))
    form = owner.get(f"/expenses/{receipt.id}/edit").text
    assert '<option value="" selected>Not set</option>' in form
    untouched = owner.post(f"/expenses/{receipt.id}", {"date": week_ago.isoformat(), "category_id": "1", "amount": "90", "note": "Checked"})
    assert "Expense updated" in untouched.text and db.get(Expense, receipt.id).method is None
    owner.post(f"/expenses/{receipt.id}", {"date": week_ago.isoformat(), "category_id": "1", "amount": "90", "method": "cash"})
    slip = db.scalar(select(Expense).where(Expense.description == "Old card slip"))
    assert "Card (not said which)" in owner.get(f"/expenses/{slip.id}/edit").text
    owner.post(f"/expenses/{slip.id}", {"date": week_ago.isoformat(), "category_id": "1", "amount": "60", "method": "credit"})
    assert balances(db) == {"cash": 66000, "digital": 0, "card": 6000}
    assert "Needs sorting" not in owner.get("/banking").text

    # A month back brings in the rest. A start in the future is refused.
    owner.post("/settings/banking", {"start": month_ago.isoformat()})
    assert balances(db)["cash"] == 466000 and len(banking.book(db).unsorted) == 1          # the old wage, not said how
    assert "cannot be in the future" in owner.post("/settings/banking", {"start": (TODAY + timedelta(days=1)).isoformat()}).text
    assert get_setting(db, banking.START_KEY) == month_ago.isoformat()
    # The start date is part of how the system is set up: starting the app again leaves it alone.
    assert banking.ensure_start(db, TODAY) == month_ago


def test_banking_agrees_with_the_rest_of_the_system(owner, db):
    """Banking shows the same money as the reports and the balances owed, entry for entry."""
    seed_demo_data(db, TODAY)
    set_setting(db, banking.START_KEY, (TODAY - timedelta(days=90)).isoformat())
    db.commit()
    shown = balances(db)
    book = banking.book(db)
    assert not book.unsorted

    def kind(name: str) -> int:
        """Everything of one kind, whichever side it is on. A credit card charge counts as paid out."""
        return sum(
            line.cents if line.account != "card" else -line.cents
            for lines in book.lines.values() for line in lines if line.kind == name
        )

    def table(sql: str) -> int:
        return int(db.execute(text(sql)).scalar() or 0)

    assert kind("client") == table("SELECT sum(amount_cents) FROM customer_payments WHERE voided_at IS NULL")
    assert -kind("worker") == table("SELECT sum(amount_cents) FROM worker_payments WHERE voided_at IS NULL")
    assert -kind("supplier") == table("SELECT sum(amount_cents) FROM supplier_payments WHERE voided_at IS NULL")
    assert -kind("expense") == table("SELECT sum(amount_cents) FROM expenses WHERE voided_at IS NULL AND pay_status = 'paid'")
    # So: what came in, less what went out, is what is in Cash and Digital less what is owed on the card.
    net = kind("client") + kind("worker") + kind("supplier") + kind("expense")
    assert shown["cash"] + shown["digital"] - shown["card"] == net
    # Looking at any of it changes nothing.
    for url in ("/banking", "/banking/cash?period=all", "/banking/digital?period=all", "/banking/card?period=all", "/reports"):
        assert owner.get(url).status_code == 200
    assert balances(db) == shown


def test_the_pages_filter_chart_and_export(owner, db):
    seed_demo_data(db, TODAY)
    set_setting(db, banking.START_KEY, (TODAY - timedelta(days=90)).isoformat())
    db.commit()
    by_hand(owner, "digital", "out", "35", reason="fee", method="other", note="Monthly fee")

    page = owner.get("/banking/digital?period=all").text
    # The chart of months: a legend for its two parts, each month reachable by keyboard, and the same figures as a table.
    for part in ('class="flow-plot"', 'class="chart-legend"', "In, above the line", "Out, below the line",
                 'class="flow-band" tabindex="0"', "Show as a table", f"{TODAY:%B} {TODAY.year}"):
        assert part in page, part
    # Where it went: one bar for each kind of spending, largest first, with its amount.
    # Past seven kinds, the smallest are added together so the list stays short.
    assert "Where it went" in page
    ranked = page.split('<table class="rank">')[1].split("</table>")[0]
    names = re.findall(r'<th scope="row">([^<]+)</th>', ranked)
    assert names[:4] == ["Suppliers", "Workers", "Lumber", "Hardware"] and names[-1] == "Everything else" and len(names) == 7
    assert 'data-tip="Suppliers|Amount: $3,000.00|Share of what went out:' in page
    # Every bar is on one scale: the largest fills the track and the rest are in proportion.
    assert re.findall(r'<rect class="chart-out" width="([\d.]+)%"', ranked)[:2] == ["100.0", "76.67"]
    assert "Download as a spreadsheet" in page and "Open</a>" in page

    # Narrowing the list: by direction, by how it was paid, by words. The balance beside a line never changes.
    fee_only = owner.get("/banking/digital?period=all&q=monthly").text
    assert "Monthly fee" in fee_only and "Paid to supplier" not in fee_only
    cheques = owner.get("/banking/digital?period=all&mode=cheque").text
    assert "Paid to supplier" in cheques and "Paid to worker" not in cheques and "Monthly fee" not in cheques
    money_in = owner.get("/banking/digital?period=all&type=in").text
    assert "Payment from client" in money_in and "Paid to supplier" not in money_in
    last_month = TODAY.replace(day=1) - timedelta(days=1)
    custom = owner.get(f"/banking/digital?from={last_month.replace(day=1).isoformat()}&to={last_month.isoformat()}").text
    assert "Monthly fee" not in custom and 'aria-current="true"' not in custom.split('id="list"')[1].split("</nav>")[0]
    assert "is not a valid date" in owner.get("/banking/digital?from=soon").text

    # The spreadsheet has the same lines, oldest first, ending on the balance.
    sheet = owner.get("/banking/digital.csv?period=all")
    assert sheet.headers["content-type"].startswith("text/csv") and "banking-digital_" in sheet.headers["content-disposition"]
    rows = sheet.text.lstrip("﻿").strip().splitlines()
    assert rows[0] == "Date,What,Details,How paid,In,Out,Balance after,Note"
    last = rows[-1].split(",")
    assert last[1] == "Bank fee" and last[5] == "35.00" and last[6] == f"{banking.book(db).balance('digital') / 100:.2f}"
    assert owner.get("/banking/card.csv?period=all").text.lstrip("﻿").startswith("Date,What,Details,How paid,Charged,Paid off,Owed after")

    assert owner.get("/banking/savings").status_code == 404 and owner.get("/banking/savings.csv").status_code == 404
    assert owner.get("/bank-entries/9999/edit").status_code == 404


def test_an_older_database_accepts_the_new_ways_of_paying(tmp_path):
    """A database created when the only ways were cash, e-transfer, cheque and card is
    upgraded in place: the rule is widened, every row is as it was, and a copy is kept."""
    path = tmp_path / "ridge.db"
    engine = make_engine(path)
    init_db(engine)
    with Session(engine) as session:
        session.add(Worker(name="Sam Ortiz", day_rate_cents=20000))
        session.flush()
        session.add(WorkerPayment(worker_id=1, date=date(2026, 1, 5), amount_cents=70000, method="cash"))
        session.add(Expense(date=date(2026, 1, 6), category_id=1, amount_cents=12345, pay_status="paid", method="card"))
        session.commit()
    engine.dispose()

    # Put the file back to how such a database was: the old list on all four tables, and the step before this one.
    old = sqlite3.connect(path)
    old.execute("PRAGMA writable_schema = ON")
    for table in migrations.METHOD_TABLES:
        sql = old.execute("SELECT sql FROM sqlite_master WHERE name = ?", (table,)).fetchone()[0]
        assert methods.NEW_LIST in sql
        old.execute("UPDATE sqlite_master SET sql = ? WHERE name = ?", (sql.replace(methods.NEW_LIST, methods.OLD_LIST), table))
    old.execute("PRAGMA writable_schema = OFF")
    old.execute("PRAGMA user_version = 6")
    old.commit()
    old.close()
    check = sqlite3.connect(path)
    with pytest.raises(sqlite3.IntegrityError):
        check.execute("INSERT INTO worker_payments (worker_id, date, amount_cents, method, note, created_at) "
                      "VALUES (1, '2026-01-07', 100, 'deposit', '', '2026-01-07T00:00:00Z')")
    check.close()

    engine = make_engine(path)
    init_db(engine)
    init_db(engine)  # a second start changes nothing
    with Session(engine) as session:
        assert session.execute(text("PRAGMA user_version")).scalar() == migrations.LATEST
        for table in migrations.METHOD_TABLES:
            sql = session.execute(text("SELECT sql FROM sqlite_master WHERE name = :n"), {"n": table}).scalar()
            assert methods.NEW_LIST in sql and methods.OLD_LIST not in sql, table
        assert [row[0] for row in session.execute(text("PRAGMA integrity_check"))] == ["ok"]
        # Every row is as it was, the old "card" included.
        assert session.scalar(select(WorkerPayment.amount_cents)) == 70000
        assert session.scalar(select(Expense.method)) == "card"
        # The new ways are accepted, and anything else is still refused by the database itself.
        session.add(WorkerPayment(worker_id=1, date=date(2026, 1, 8), amount_cents=100, method="deposit"))
        session.add(Expense(date=date(2026, 1, 8), category_id=1, amount_cents=100, pay_status="paid", method="credit"))
        session.commit()
        with pytest.raises(IntegrityError):
            session.execute(text("UPDATE worker_payments SET method = 'bitcoin'"))
        session.rollback()
    engine.dispose()
    assert (tmp_path / "ridge.db.before-step-7").exists()


def test_banking_needs_login(anon):
    for url in ("/banking", "/banking/cash", "/banking/digital", "/banking/card", "/banking/cash.csv", "/bank-entries/1/edit"):
        response = anon.get(url, follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == "/login", url
    for url in ("/banking/cash/entries", "/bank-entries/1/void", "/bank-entries/1/delete", "/settings/banking"):
        assert anon.post(url, data={"reason": "x"}, follow_redirects=False).status_code in (303, 403), url
