"""Banking: Cash, Digital and the credit card, worked out from what is entered elsewhere.

The balances are never stored, so these tests check them against a second, separate
calculation made straight from the tables (`expected`), after every kind of change."""
from __future__ import annotations

import re
import sqlite3
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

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
    Category,
    CustomerPayment,
    Expense,
    House,
    Project,
    Supplier,
    SupplierPayment,
    WorkDay,
    Worker,
    WorkerPayment,
)
from app.routes.banking import _chosen, _periods
from app.services import banking
from app.util import today

TODAY = today("America/Toronto")
PAST = TODAY - timedelta(days=1)
DIGITAL = ("etransfer", "cheque", "deposit", "debit", "other")


def count(db, model) -> int:
    return db.scalar(select(func.count()).select_from(model))


def long(day: date) -> str:
    return f"{day:%b} {day.day}, {day.year}"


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
            int(get_setting(db, banking.CARD_OPENING_KEY, "0"))       # what it already owed on the start date
            + total(f"SELECT sum(amount_cents) FROM expenses WHERE {live} AND pay_status = 'paid' AND method = 'credit'")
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
    owner.post(f"/expenses/{screws.id}", {**pay, "category_id": "1", "amount": "150", "method": "cash", "description": "Screws",
                                          "reason": "It was paid from the till"})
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
    owner.post(f"/expenses/{receipt.id}", {"date": week_ago.isoformat(), "category_id": "1", "amount": "90", "method": "cash",
                                           "reason": "Sorting it for Banking"})
    slip = db.scalar(select(Expense).where(Expense.description == "Old card slip"))
    assert "Card (not said which)" in owner.get(f"/expenses/{slip.id}/edit").text
    owner.post(f"/expenses/{slip.id}", {"date": week_ago.isoformat(), "category_id": "1", "amount": "60", "method": "credit",
                                        "reason": "Sorting it for Banking"})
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
    assert owner.get("/banking/card.csv?period=all").text.lstrip("﻿").startswith("Date,What,Details,How paid,Charged,Paid off or refunded,Owed after")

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


# ---------- what the review of Banking found, and what was done about each ----------

def test_a_date_after_today_is_refused_on_every_form(owner, db):
    """Banking counts an entry from the moment it is saved, so one dated ahead would be in
    today's balance before the money moved. A payment or an expense is dated today or earlier."""
    project, worker, supplier = setup(owner, db)
    owner.post("/projects/fence/new", {"fence_type": "multiple", "subdivision_name": "Maple Grove", "house_numbers": "101"})
    house = db.scalar(select(House))
    tomorrow = (TODAY + timedelta(days=1)).isoformat()
    form = {"date": tomorrow, "amount": "100", "method": "cash"}
    for url, more in (
        (f"/project/{project.id}/payments", {}),
        (f"/houses/{house.id}/payments", {}),
        ("/payments", {"project_id": str(project.id)}),
        (f"/workers/{worker.id}/payments", {}),
        (f"/suppliers/{supplier.id}/payments", {}),
        ("/expenses", {"category_id": "1"}),
    ):
        refused = owner.post(url, {**form, **more})
        assert refused.status_code == 400 and "The date cannot be in the future" in refused.text, url
        # The form comes back as it was typed, and the date box itself stops at today.
        assert 'value="100"' in refused.text and f'value="{tomorrow}"' in refused.text, url
        assert f'max="{TODAY.isoformat()}"' in refused.text, url
    assert (count(db, Expense), count(db, CustomerPayment), count(db, WorkerPayment), count(db, SupplierPayment)) == (0, 0, 0, 0)
    assert balances(db) == {"cash": 0, "digital": 0, "card": 0}

    # Saved today and then moved ahead: refused the same way, with nothing changed.
    owner.post(f"/workers/{worker.id}/payments", {**form, "date": TODAY.isoformat()})
    wage = db.scalar(select(WorkerPayment))
    moved = owner.post(f"/worker-payments/{wage.id}/edit", {**form, "reason": "Paid tomorrow"})
    assert moved.status_code == 400 and "The date cannot be in the future" in moved.text
    expense(owner, "40", "cash", description="Coffee")
    coffee = db.scalar(select(Expense))
    moved = owner.post(f"/expenses/{coffee.id}", {"date": tomorrow, "category_id": "1", "amount": "40", "method": "cash", "reason": "x"})
    assert moved.status_code == 400 and "The date cannot be in the future" in moved.text
    db.expire_all()
    assert (wage.date, coffee.date) == (TODAY, TODAY) and balances(db)["cash"] == -14000

    # One saved with a later date before this was the rule keeps it. It counts, the pages
    # say so, and it can still be changed or have its date put right.
    ahead = TODAY + timedelta(days=400)
    db.add(CustomerPayment(project_id=project.id, date=ahead, amount_cents=100000, method="cash", note="Dated a year ahead"))
    db.commit()
    old = db.scalar(select(CustomerPayment))
    assert balances(db)["cash"] == 86000
    cash = owner.get("/banking/cash").text
    assert "1 entry dated after today is already counted in this figure" in cash and "($1,000.00 in)" in cash
    assert "Dated a year ahead" not in cash                                      # not in this month's list
    listed = owner.get(f"/banking/cash?from={tomorrow}").text
    assert "Dated a year ahead" in listed and "After today</span>" in listed and f"From {long(TODAY + timedelta(days=1))} on" in listed
    assert "Some entries are dated after today" in owner.get("/banking").text
    assert "Everything since " in owner.get("/banking/cash?period=all").text
    edit = f"/customer-payments/{old.id}/edit"
    assert f'max="{ahead.isoformat()}"' in owner.get(edit).text
    kept = owner.post(edit, {"date": ahead.isoformat(), "amount": "900", "method": "cash", "reason": "Counted again"})
    assert "Payment changed." in kept.text and balances(db)["cash"] == 76000
    later = owner.post(edit, {"date": (ahead + timedelta(days=1)).isoformat(), "amount": "900", "method": "cash", "reason": "x"})
    assert later.status_code == 400 and "The date cannot be in the future" in later.text
    fixed = owner.post(edit, {"date": TODAY.isoformat(), "amount": "900", "method": "cash", "reason": "The year was typed wrong"})
    assert "Payment changed." in fixed.text and balances(db)["cash"] == 76000
    assert "dated after today" not in owner.get("/banking/cash").text and "dated after today" not in owner.get("/banking").text


def test_last_three_months_is_three_months():
    """This month and the two before it, in every month of the year (2028 is a leap year)."""
    for year in (2026, 2027, 2028):
        for month in range(1, 13):
            for day in (1, 15, 28):
                today_ = date(year, month, day)
                period = next(p for p in _periods(today_) if p["key"] == "quarter")
                covered = set()
                at = period["first"]
                while at <= period["last"]:
                    covered.add((at.year, at.month))
                    at += timedelta(days=1)
                back = [(year + (month - 1 - n) // 12, (month - 1 - n) % 12 + 1) for n in range(3)]
                assert covered == set(back), today_
                assert period["first"].day == 1 and period["last"] == banking.month_bounds(today_)[1], today_


def test_a_period_is_named_from_the_day_banking_starts():
    """Nothing dated before the start date is counted, so a period that begins earlier is
    named from the start date, and one that ends before it says nothing in it is counted."""
    today_, start = date(2026, 12, 23), date(2026, 12, 21)

    def chosen(**query):
        return _chosen(SimpleNamespace(query_params=query), today_, start)

    month = chosen(period="month")
    assert (month["first"], month["last"], month["span"], month["cut"]) == (start, date(2026, 12, 31), "Dec 21, 2026 to Dec 31, 2026", True)
    year = chosen(period="year")
    assert (year["first"], year["span"], year["cut"]) == (start, "Dec 21, 2026 to Dec 31, 2026", True)
    last = chosen(period="last")
    assert last["before_start"] and last["span"] == "Nov 1, 2026 to Nov 30, 2026" and not last["cut"]
    everything = chosen(period="all")
    assert (everything["first"], everything["last"], everything["span"], everything["cut"]) == (start, None, "Everything since Dec 21, 2026", False)
    typed = chosen(**{"from": "2026-12-01", "to": "2026-12-25"})
    assert (typed["first"], typed["typed_first"], typed["span"], typed["cut"]) == (start, date(2026, 12, 1), "Dec 21, 2026 to Dec 25, 2026", True)
    assert chosen(**{"from": "2026-12-22"})["span"] == "From Dec 22, 2026 on"
    assert chosen(to="2026-12-10")["before_start"] and chosen(to="2026-12-10")["span"] == "Up to Dec 10, 2026"
    # A period wholly inside what is counted is left as it is.
    inside = _chosen(SimpleNamespace(query_params={"period": "month"}), date(2027, 2, 10), start)
    assert (inside["first"], inside["span"], inside["cut"], inside["before_start"]) == (date(2027, 2, 1), "Feb 1, 2027 to Feb 28, 2027", False, False)


def test_the_pages_and_the_spreadsheet_say_from_when_they_count(owner, db):
    project, worker, supplier = setup(owner, db)
    first_of_month = TODAY.replace(day=1)
    last_month = first_of_month - timedelta(days=1)
    owner.post(f"/project/{project.id}/payments", {"date": last_month.isoformat(), "amount": "1000", "method": "cash"})
    owner.post(f"/project/{project.id}/payments", {"date": TODAY.isoformat(), "amount": "50", "method": "cash"})
    assert balances(db)["cash"] == 5000
    landing = owner.get("/banking").text
    cash = owner.get("/banking/cash").text
    sheet = owner.get("/banking/cash.csv").headers["content-disposition"]
    if TODAY > first_of_month:      # the start date (today) falls inside this month
        assert f"since {TODAY:%b} {TODAY.day} $50.00 in" in landing and "this month" not in landing
        assert f"(counted from {long(TODAY)}, the day Banking starts)" in cash
        assert f"{TODAY:%B} {TODAY.year}, from {TODAY:%b} {TODAY.day}" in cash          # the chart's table
    else:
        assert "this month $50.00 in" in landing
    assert f"banking-cash_{TODAY.isoformat()}_" in sheet
    before = owner.get("/banking/cash?period=last").text
    assert f"is before {long(TODAY)}, the day Banking counts from, so nothing in it is counted here" in before
    # Saving an entry dated before the start says that Banking leaves it out.
    late = owner.post(f"/project/{project.id}/payments", {"date": last_month.isoformat(), "amount": "500", "method": "cash"})
    assert "Payment of $500.00 recorded." in late.text
    assert f"It is dated before {long(TODAY)}, the day Banking counts from, so Banking does not count it." in late.text
    paid = owner.post("/expenses", {"date": last_month.isoformat(), "category_id": "1", "amount": "20", "method": "cash"})
    assert "Expense saved." in paid.text and "so Banking does not count it" in paid.text
    owed = owner.post("/expenses", {"date": last_month.isoformat(), "category_id": "1", "amount": "20", "pay_status": "on_account",
                                    "supplier_id": str(supplier.id)})
    assert "Expense saved." in owed.text and "does not count it" not in owed.text      # on account never moves Banking
    counted = db.scalar(select(CustomerPayment).where(CustomerPayment.date == TODAY))
    moved = owner.post(f"/customer-payments/{counted.id}/edit", {"date": last_month.isoformat(), "amount": "50", "method": "cash",
                                                                 "reason": "It came in last month"})
    assert "Payment changed." in moved.text and "so Banking does not count it" in moved.text and balances(db)["cash"] == 0


def test_the_card_starts_from_what_it_owed(owner, db):
    """The first bills pay for purchases made before Banking started. Without what the card
    owed that day they leave it below zero for good; with it, the figure is what is owed."""
    setup(owner, db)
    by_hand(owner, "digital", "in", "5000", reason="owner", method="etransfer")
    by_hand(owner, "card", "move", "1200", from_account="digital")
    assert balances(db) == {"cash": 0, "digital": 380000, "card": -120000}
    assert "enter what was owed that day in Settings" in owner.get("/banking/card").text
    assert 'name="card_opening" value="0.00"' in owner.get("/settings").text

    saved = owner.post("/settings/banking", {"start": TODAY.isoformat(), "card_opening": "1,200.00"})
    assert "Owed on the credit card is $0.00, counting $1,200.00 owed on that day." in saved.text
    assert balances(db) == {"cash": 0, "digital": 380000, "card": 0}
    # (In the test everything is saved within a second; by hand the bill was paid a minute earlier.)
    for entry in db.scalars(select(BankEntry)).all():
        entry.created_at -= timedelta(minutes=1)
    db.commit()
    expense(owner, "80", "credit", description="Saw blades")
    assert balances(db) == {"cash": 0, "digital": 380000, "card": 8000}

    card = owner.get("/banking/card").text
    assert "starting at $1,200.00 owed that day" in card and "Owed on the card at the start" in card
    # It is where the total starts, not something charged this month.
    assert "<b>$80.00</b> charged" in card and "<b>$1,200.00</b> paid off" in card and "Below zero" not in card
    rows = owner.get("/banking/card.csv?period=all").text.lstrip("\ufeff").strip().splitlines()
    assert rows[1] == f"{TODAY.isoformat()},Owed on the card at the start,As set in Settings,,,,1200.00,"
    assert rows[-1].split(",")[4:7] == ["80.00", "", "80.00"]
    assert "counting $1,200.00 owed when Banking started" in owner.get("/banking").text
    # The Reports spreadsheet of entries made by hand carries it too, so the card can be
    # added up from the spreadsheets: 1,200.00 owed, less the bill of 1,200.00, plus 80.00 bought.
    made = owner.get(f"/export/banking.csv?from={TODAY.isoformat()}&to={TODAY.isoformat()}").text.lstrip("\ufeff").strip().splitlines()
    assert f"{TODAY.isoformat()},Owed on the card at the start,,Credit card,1200.00,As set in Settings,,,,,yes" in made
    assert sum(1 for row in made if "Owed on the card at the start" in row) == 1
    before = (TODAY - timedelta(days=30)).isoformat()
    assert "Owed on the card at the start" not in owner.get(f"/export/banking.csv?from={before}&to={before}").text
    lines = banking.book(db).lines["card"]
    assert [(line.kind, line.cents, line.balance) for line in lines] == [("opening", 120000, 120000), ("manual", -120000, 0), ("expense", 8000, 8000)]

    # What is refused, and what is left alone.
    assert "Owed on the credit card: " in owner.post("/settings/banking", {"start": TODAY.isoformat(), "card_opening": "12,50"}).text
    earlier = TODAY - timedelta(days=3)
    owner.post("/settings/banking", {"start": earlier.isoformat()})          # a page loaded before the box existed
    assert get_setting(db, banking.CARD_OPENING_KEY) == "120000" and balances(db)["card"] == 8000
    assert "Nothing was changed." in owner.post("/settings/banking", {"start": earlier.isoformat(), "card_opening": "1200"}).text
    cleared = owner.post("/settings/banking", {"start": earlier.isoformat(), "card_opening": ""})
    assert "Banking now counts" in cleared.text and balances(db)["card"] == -112000

    # Each change is kept with what it was and what it became, and Settings shows them.
    page = owner.get("/settings").text
    for part in (
        "Owed on the credit card that day $0.00 changed to $1,200.00",
        f"Counting from {long(TODAY)} changed to {long(earlier)}",
        "Owed on the credit card that day $1,200.00 changed to $0.00",
    ):
        assert part in page, part
    kept = db.scalars(select(AuditLog).where(AuditLog.entity == banking.SETTINGS_ENTITY).order_by(AuditLog.id)).all()
    assert len(kept) == 3 and '"card_opening": 0' in kept[0].before_json and '"card_opening": 120000' in kept[0].after_json
    assert f'"start": "{TODAY.isoformat()}"' in kept[1].before_json and f'"start": "{earlier.isoformat()}"' in kept[1].after_json


def test_a_refund_to_the_card_is_not_called_paid_off(owner, db):
    setup(owner, db)
    by_hand(owner, "digital", "in", "1000", reason="owner", method="etransfer")
    expense(owner, "80", "credit", description="Saw blades")
    expense(owner, "15", "credit", is_return="1", description="One blade returned")
    by_hand(owner, "card", "move", "40", from_account="digital")
    assert balances(db) == {"cash": 0, "digital": 96000, "card": 2500}
    card = owner.get("/banking/card").text
    assert "<b>$80.00</b> charged" in card and "<b>$40.00</b> paid off, <b>$15.00</b> refunded" in card
    assert "what is owed changed by <b>$25.00</b>" in card and "Paid off or refunded, below the line" in card
    assert owner.get("/banking/card.csv").text.lstrip("\ufeff").startswith("Date,What,Details,How paid,Charged,Paid off or refunded,Owed after")
    # With nothing refunded the sentence stays as it was.
    assert "refunded," not in owner.get("/banking/digital").text


def test_entries_made_by_hand_before_a_later_start_date_stay_in_reach(owner, db):
    """A payment dated before the start date is still on its own page. A deposit made by
    hand has no other page, so each side lists the ones the start date was moved past."""
    setup(owner, db)
    first, second = TODAY - timedelta(days=10), TODAY - timedelta(days=9)
    owner.post("/settings/banking", {"start": first.isoformat()})
    by_hand(owner, "cash", "in", "5000", reason="owner", note="Opening float", date=first.isoformat())
    by_hand(owner, "cash", "move", "1200", to_account="digital", date=second.isoformat())
    by_hand(owner, "cash", "out", "40", reason="other", note="Parking", date=second.isoformat())
    parking = db.scalar(select(BankEntry).where(BankEntry.note == "Parking"))
    owner.post(f"/bank-entries/{parking.id}/void", {"side": "cash", "reason": "Not business"})
    assert balances(db) == {"cash": 380000, "digital": 120000, "card": 0}

    moved = owner.post("/settings/banking", {"start": TODAY.isoformat()})
    assert "3 entries made by hand are dated before that day and are not counted now" in moved.text
    assert balances(db) == {"cash": 0, "digital": 0, "card": 0}
    cash = owner.get("/banking/cash").text
    assert 'Made by hand before the start date <span class="count">3</span>' in cash
    for part in ("Opening float", "Moved to Digital", "Parking", "Not business"):
        assert part in cash.split('id="before-start"')[1], part
    digital = owner.get("/banking/digital").text
    assert 'Made by hand before the start date <span class="count">1</span>' in digital and "Moved from Cash" in digital
    assert "Made by hand before the start date" not in owner.get("/banking/card").text

    # Each can still be put right: its note alone, its amount with a reason, void, delete.
    float_ = db.scalar(select(BankEntry).where(BankEntry.note == "Opening float"))
    edit = f"/bank-entries/{float_.id}/edit"
    assert "so it counts in no balance" in owner.get(f"{edit}?side=cash").text
    same = {"amount": "5000", "date": first.isoformat(), "side": "cash"}
    assert "Note saved." in owner.post(edit, {**same, "note": "Float, counted twice"}).text
    assert "Entry changed." in owner.post(edit, {**same, "amount": "4900", "note": "Float, counted twice", "reason": "Counted again"}).text
    # A new date still has to be one Banking counts.
    assert "Banking counts entries from" in owner.post(edit, {**same, "date": (TODAY - timedelta(days=5)).isoformat(), "reason": "x"}).text
    move = db.scalar(select(BankEntry).where(BankEntry.kind == "move"))
    voided = owner.post(f"/bank-entries/{move.id}/void", {"side": "cash", "reason": "Never banked"})
    assert "Entry voided" in voided.text and "below zero" not in voided.text
    gone = owner.post(f"/bank-entries/{parking.id}/delete", {"side": "cash", "reason": "Cleaning up"})
    assert "Deleted: Withdrawal of $40.00 from Cash" in gone.text
    assert balances(db) == {"cash": 0, "digital": 0, "card": 0}
    # Moving the start date back counts what is left of them again.
    back = owner.post("/settings/banking", {"start": first.isoformat()})
    assert "not counted now" not in back.text and balances(db) == {"cash": 490000, "digital": 0, "card": 0}


def test_the_below_zero_warning_follows_what_the_save_did_to_cash(owner, db):
    """The sentence is added when a save took cash in hand lower and left it below zero:
    whatever kind of entry did it, and not when the save left cash where it was."""
    project, worker, supplier = setup(owner, db)
    assert "Cash in hand is now −$0.01, below zero" in expense(owner, "0.01", "cash", description="One cent").text
    # A cash wage that Banking does not count (dated before the start) moves nothing.
    old = owner.post(f"/workers/{worker.id}/payments", {"date": (TODAY - timedelta(days=10)).isoformat(), "amount": "700", "method": "cash"})
    assert "Payment to worker recorded." in old.text and "below zero" not in old.text and "so Banking does not count it" in old.text
    # Nor does a change to a note.
    cent = db.scalar(select(Expense))
    noted = owner.post(f"/expenses/{cent.id}", {"date": TODAY.isoformat(), "category_id": "1", "amount": "0.01", "method": "cash",
                                                 "description": "One cent", "note": "Found on the floor"})
    assert "Expense updated." in noted.text and "below zero" not in noted.text
    assert balances(db)["cash"] == -1

    # A client's cash payment going away lowers cash just as paying a worker does.
    pay = {"date": TODAY.isoformat(), "method": "cash"}
    owner.post(f"/project/{project.id}/payments", {**pay, "amount": "1000"})
    assert "below zero" not in owner.post(f"/workers/{worker.id}/payments", {**pay, "amount": "900"}).text
    first = db.scalar(select(CustomerPayment))
    assert "Payment voided. Cash in hand is now −$900.01, below zero" in owner.post(f"/customer-payments/{first.id}/void", {"reason": "It bounced"}).text
    owner.post(f"/project/{project.id}/payments", {**pay, "amount": "1000", "note": "Second"})
    second = db.scalar(select(CustomerPayment).where(CustomerPayment.note == "Second"))
    lowered = owner.post(f"/customer-payments/{second.id}/edit", {**pay, "amount": "50", "note": "Second", "reason": "Counted again"})
    assert "Payment changed. Cash in hand is now −$850.01, below zero" in lowered.text
    cheque = owner.post(f"/customer-payments/{second.id}/edit", {**pay, "amount": "50", "method": "cheque", "note": "Second", "reason": "It was a cheque"})
    assert "Payment changed. Cash in hand is now −$900.01, below zero" in cheque.text
    owner.post(f"/project/{project.id}/payments", {**pay, "amount": "2000", "note": "Third"})
    third = db.scalar(select(CustomerPayment).where(CustomerPayment.note == "Third"))
    deleted = owner.post(f"/customer-payments/{third.id}/delete", {"reason": "Entered twice"})
    assert "Payment of $2,000.00 deleted. It is listed in the history. Cash in hand is now −$900.01, below zero" in deleted.text
    # Voiding a cash refund takes that cash back out; raising cash never warns.
    expense(owner, "30", "cash", is_return="1", description="Returned")
    refund = db.scalar(select(Expense).where(Expense.description == "Returned"))
    assert "Expense voided. Cash in hand is now −$900.01, below zero" in owner.post(f"/expenses/{refund.id}/void", {"reason": "Not returned"}).text
    wage = db.scalar(select(WorkerPayment).where(WorkerPayment.amount_cents == 90000))
    assert "below zero" not in owner.post(f"/worker-payments/{wage.id}/void", {"reason": "Not paid yet"}).text
    assert balances(db)["cash"] == -1


def test_a_way_of_paying_on_a_move_can_be_taken_off(owner, db):
    setup(owner, db)
    by_hand(owner, "cash", "move", "200", to_account="digital")
    move = db.scalar(select(BankEntry))
    edit = f"/bank-entries/{move.id}/edit"
    same = {"amount": "200", "date": TODAY.isoformat(), "side": "digital"}
    assert '<option value="" selected>Not said</option>' in owner.get(edit).text
    owner.post(edit, {**same, "method": "debit", "reason": "It was the debit card"})
    db.expire_all()
    assert move.method == "debit" and '<option value="" >Not said</option>' in owner.get(edit).text
    refused = owner.post(edit, {**same, "method": ""})
    assert refused.status_code == 400 and "Say why the payment is being changed" in refused.text
    cleared = owner.post(edit, {**same, "method": "", "reason": "No card was used"})
    db.expire_all()
    assert "Entry changed." in cleared.text and move.method is None and "paid by Debit card to not set" in cleared.text
    assert balances(db) == {"cash": -20000, "digital": 20000, "card": 0}
    # A deposit into Digital still has to say how it came.
    by_hand(owner, "digital", "in", "100", reason="loan", method="etransfer")
    loan = db.scalar(select(BankEntry).where(BankEntry.kind == "in"))
    page = owner.get(f"/bank-entries/{loan.id}/edit").text
    assert "Not said" not in page and "Not set" not in page
    refused = owner.post(f"/bank-entries/{loan.id}/edit", {"amount": "100", "date": TODAY.isoformat(), "method": "", "reason": "x"})
    assert refused.status_code == 400 and "Choose how it was paid" in refused.text


def test_where_it_went_keeps_a_category_apart_from_a_kind_of_the_same_name(owner, db):
    project, worker, supplier = setup(owner, db)
    owner.post("/settings/categories", {"name": "Workers"})
    owner.post("/settings/categories", {"name": "Tools | small"})
    named = {c.name: str(c.id) for c in db.scalars(select(Category))}
    pay = {"date": TODAY.isoformat()}
    owner.post(f"/workers/{worker.id}/payments", {**pay, "amount": "300", "method": "etransfer"})
    owner.post("/expenses", {**pay, "category_id": named["Workers"], "amount": "120", "method": "debit", "description": "Gloves"})
    owner.post("/expenses", {**pay, "category_id": named["Tools | small"], "amount": "30", "method": "debit"})
    page = owner.get("/banking/digital").text
    ranked = page.split('<table class="rank">')[1].split("</table>")[0]
    assert re.findall(r'<th scope="row">([^<]+)</th>', ranked) == ["Workers", "Workers (expense category)", "Tools | small"]
    # "|" separates the parts of a pop-up, so one typed into a name is shown as "/".
    assert 'data-tip="Tools / small|Amount: $30.00|Share of what went out: 7%"' in page
    assert 'data-tip="Workers (expense category)|Amount: $120.00|' in page
    # On its own, with no payment to a worker in the period, the category still says what it is.
    wage = db.scalar(select(WorkerPayment))
    owner.post(f"/worker-payments/{wage.id}/void", {"reason": "Not paid"})
    alone = owner.get("/banking/digital").text.split('<table class="rank">')[1].split("</table>")[0]
    assert re.findall(r'<th scope="row">([^<]+)</th>', alone) == ["Workers (expense category)", "Tools | small"]


def test_entries_saved_in_the_same_second_are_listed_as_entered(db):
    stamp = datetime(TODAY.year, TODAY.month, TODAY.day, 15, 0, 0, tzinfo=timezone.utc)
    for n in range(1, 13):
        db.add(Expense(date=TODAY, category_id=1, amount_cents=100 * n, pay_status="paid", method="cash", created_at=stamp))
    db.add(WorkerPayment(worker_id=1, date=TODAY, amount_cents=5000, method="cash", created_at=stamp))
    db.add(Worker(name="Sam Ortiz", day_rate_cents=20000))
    db.commit()
    lines = banking.book(db).lines["cash"]
    # A payment to a worker comes before an expense of the same second; then 1, 2, 3 ... 12, not 1, 10, 11, 12, 2.
    assert [-line.cents for line in lines] == [5000] + [100 * n for n in range(1, 13)]
    running = 0
    for line in lines:
        running += line.cents
        assert line.balance == running
    assert balances(db)["cash"] == -12800


def test_the_spreadsheets_carry_the_entries_made_by_hand(owner, db):
    setup(owner, db)
    earlier = TODAY - timedelta(days=4)
    owner.post("/settings/banking", {"start": earlier.isoformat()})
    by_hand(owner, "cash", "in", "500", reason="owner", note="Float for the week", date=earlier.isoformat())
    by_hand(owner, "cash", "move", "200", to_account="digital")
    by_hand(owner, "cash", "out", "75", reason="owner", note="=Drawings")
    by_hand(owner, "digital", "move", "60", to_account="card", method="etransfer")
    drawings = db.scalar(select(BankEntry).where(BankEntry.kind == "out"))
    owner.post(f"/bank-entries/{drawings.id}/void", {"side": "cash", "reason": "Not taken"})
    owner.post("/settings/banking", {"start": TODAY.isoformat()})
    sheet = owner.get(f"/export/banking.csv?from={earlier.isoformat()}&to={TODAY.isoformat()}")
    assert sheet.headers["content-type"].startswith("text/csv")
    rows = sheet.text.lstrip("\ufeff").strip().splitlines()
    assert rows[0] == "Date,Type,From,To,Amount,What it is,How,Note,Voided,Void reason,Counted in Banking"
    assert rows[1] == f"{earlier.isoformat()},Deposit,,Cash,500.00,Owner put money in,,Float for the week,,,no: dated before the day Banking counts from"
    assert rows[2] == f"{TODAY.isoformat()},Move,Cash,Digital,200.00,Moved to Digital,,,,,yes"
    assert rows[3] == f"{TODAY.isoformat()},Withdrawal,Cash,,75.00,Owner took money out,,'=Drawings,yes,Not taken,no: voided"
    assert rows[4] == f"{TODAY.isoformat()},Credit card bill payment,Digital,Credit card,60.00,Credit card bill paid,E-transfer,,,,yes"
    assert len(rows) == 5 and "Banking entries CSV" in owner.get("/reports").text


def test_a_refused_entry_comes_back_as_it_was_typed(owner, db):
    """A payment the server refuses is not answered with an empty form: what was typed
    and ticked is still there, with the reason beside it, and nothing was saved."""
    project, worker, supplier = setup(owner, db)
    owner.post("/projects/fence/new", {"fence_type": "multiple", "subdivision_name": "Maple Grove", "house_numbers": "101, 103"})
    houses = db.scalars(select(House).order_by(House.id)).all()
    owner.post("/schedule/cell", {"worker_id": str(worker.id), "date": PAST.isoformat(), "project_id": "general"})
    day = db.scalar(select(WorkDay))
    owner.post(f"/schedule/day/{day.id}", {"action": "full"})

    typed = {"date": PAST.isoformat(), "amount": "2oo", "method": "cash", "note": "week 51"}
    refused = owner.post(f"/workers/{worker.id}/payments", {**typed, f"day_{day.id}": "1", "form_token": "one-go"})
    assert refused.status_code == 400 and "is not a valid amount" in refused.text
    for part in ('value="2oo"', f'value="{PAST.isoformat()}"', 'value="week 51"', '<option value="cash" selected>',
                 f'name="day_{day.id}" value="1" data-cents="20000" checked'):
        assert part in refused.text, part
    # A comma typed for the cents is refused and explained, not saved as a hundred times more.
    comma = owner.post(f"/suppliers/{supplier.id}/payments", {**typed, "amount": "12,50"})
    assert comma.status_code == 400 and "Use a point for the cents, as in 12.50" in comma.text and 'value="12,50"' in comma.text
    finance = owner.post(f"/project/{project.id}/payments", {**typed, "amount": "12.345", "note": "Deposit, cheque 104"})
    assert finance.status_code == 400 and "Use at most two decimal places" in finance.text
    assert 'value="12.345"' in finance.text and ">Deposit, cheque 104</textarea>" in finance.text
    row = owner.post(f"/houses/{houses[1].id}/payments", {**typed, "amount": "0"})
    assert row.status_code == 400 and "House 103: The amount cannot be zero." in row.text
    assert row.text.count('value="week 51"') == 1                        # in that house's row only
    assert row.text.split(f'id="house-{houses[1].id}"')[1].count('value="week 51"') == 1
    bank = by_hand(owner, "cash", "in", "12,50", reason="loan", note="From the bank")
    assert bank.status_code == 400 and "Use a point for the cents" in bank.text
    for part in ('<details class="bank-add" open>', 'value="12,50"', '<option value="loan" selected>', 'value="From the bank"'):
        assert part in bank.text, part
    assert bank.text.count('<details class="bank-add" open>') == 1
    assert (count(db, WorkerPayment), count(db, SupplierPayment), count(db, CustomerPayment), count(db, BankEntry)) == (0, 0, 0, 0)

    # Put right and sent again, the first form saves once.
    done = owner.post(f"/workers/{worker.id}/payments", {**typed, "amount": "200", f"day_{day.id}": "1", "form_token": "one-go"})
    assert "Payment to worker recorded. 1 day marked paid" in done.text and count(db, WorkerPayment) == 1


def test_an_empty_chart_does_not_say_nothing_ever_moved(owner, db):
    project, worker, supplier = setup(owner, db)
    assert "Nothing has moved here yet" in owner.get("/banking/cash").text
    set_setting(db, banking.START_KEY, (TODAY - timedelta(days=800)).isoformat())
    db.add(CustomerPayment(project_id=project.id, date=TODAY - timedelta(days=500), amount_cents=50000, method="cash"))
    db.commit()
    cash = owner.get("/banking/cash").text
    assert money(50000) in cash and "Nothing has moved here in the last twelve months" in cash
    assert "Nothing has moved here yet" not in cash and "last 12 months" in cash
    assert "Nothing has moved here yet" in owner.get("/banking/digital").text


def test_a_deleted_expense_says_how_it_was_paid(owner, db):
    setup(owner, db)
    expense(owner, "50", "cash", description="Coffee")
    expense(owner, "61", "credit", description="Blades")
    for row in db.scalars(select(Expense)).all():
        owner.post(f"/expenses/{row.id}/delete", {"reason": "Entered twice"})
    lines = [line.summary for line in db.scalars(select(AuditLog).where(AuditLog.action == "delete").order_by(AuditLog.id))]
    assert lines[0].endswith("· General · Coffee · Cash") and lines[1].endswith("· General · Blades · Credit card")


def test_odd_requests_get_a_plain_answer(owner, db):
    """A number in the address that nothing could be stored under is Not found, and a
    forged form is refused, where both used to end in an error page."""
    huge = "9" * 30
    for url in (f"/bank-entries/{huge}/edit", f"/expenses/{huge}/edit", f"/workers/{huge}", f"/suppliers/{huge}",
                f"/project/{huge}", f"/invoices/{huge}", f"/quotes/{huge}", f"/customer-payments/{huge}/edit"):
        assert owner.get(url).status_code == 404, url
    assert owner.post(f"/bank-entries/{huge}/void", {"reason": "x"}).status_code == 404
    assert owner.get(f"/expenses?scope={huge}&category={huge}").status_code == 200
    assert owner.post("/expenses", {"date": TODAY.isoformat(), "category_id": huge, "amount": "5", "method": "cash"}).status_code == 400
    assert owner.get("/schedule?week=9999-12-30").status_code == 404
    assert owner.post_without_token("/banking/cash/entries", {"csrf_token": "é" * 12, "kind": "in"}).status_code == 403
    assert count(db, BankEntry) == 0
