"""End-to-end checks through the real pages: login, projects, expenses, labour, payments."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.cli import seed_demo_data
from app.models import (
    AuditLog,
    CustomerPayment,
    CustomerPaymentEdit,
    Expense,
    ExpenseEdit,
    House,
    Project,
    Supplier,
    SupplierPayment,
    SupplierPaymentEdit,
    WorkDay,
    Worker,
    WorkerPayment,
    WorkerPaymentEdit,
)
from app.services.schedule import plan_day
from app.services.totals import house_finance, project_totals, supplier_balances, worker_balances
from app.util import monday_of, today

from .conftest import TEST_PASSWORD, log_in

TODAY = today("America/Toronto")
PAST = TODAY - timedelta(days=1)


def count(db, model) -> int:
    return db.scalar(select(func.count()).select_from(model))


# ---------- access ----------

def test_pages_need_login(anon):
    for url in ("/", "/schedule", "/workers", "/reports", "/export/expenses.csv"):
        response = anon.get(url, follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == "/login"
    assert anon.get("/healthz").text == "ok"
    for url in ("/docs", "/openapi.json", "/nothing-here"):
        assert anon.get(url).status_code == 404


def test_login_logout_and_headers(anon):
    assert log_in(anon, "wrong-password-entirely").status_code == 401
    assert log_in(anon).status_code == 303
    home = anon.get("/")
    assert home.status_code == 200 and "Fences" in home.text and "Other projects" in home.text
    assert "script-src 'self'" in home.headers["content-security-policy"]
    assert home.headers["x-frame-options"] == "DENY"
    assert home.headers["x-content-type-options"] == "nosniff"
    assert home.headers["cache-control"] == "no-store"


def test_lockout_after_five_failures(anon):
    for _ in range(5):
        assert log_in(anon, "wrong-password-entirely").status_code == 401
    locked = log_in(anon)  # the right password is refused while locked
    assert locked.status_code == 429 and "Too many failed attempts" in locked.text


def test_post_needs_csrf_token(owner, db):
    response = owner.post_without_token("/workers", {"name": "No Token", "day_rate": "200"})
    assert response.status_code == 403
    assert count(db, Worker) == 0


# ---------- projects ----------

def test_fence_multiple_houses_and_shared_expense(owner, db):
    page = owner.post(
        "/projects/fence/new",
        {
            "fence_type": "multiple",
            "subdivision_name": "Maple Grove",
            "house_numbers": "101, 103\n105, 101",
            "price": "8,000",
        },
    )
    assert page.status_code == 200 and "Maple Grove" in page.text
    project = db.scalar(select(Project))
    # The price typed is for each house; the project has none of its own.
    assert (project.section, project.fence_type, project.price_cents) == ("fence", "multiple", None)
    houses = db.scalars(select(House).order_by(House.id)).all()
    assert [h.house_number for h in houses] == ["101", "103", "105"]  # the repeat is dropped
    assert [h.price_cents for h in houses] == [800000] * 3

    # One delivery for the whole street, on account with a supplier typed in on the spot.
    shared = {
        "date": PAST.isoformat(), "project_id": str(project.id), "category_id": "1",
        "amount": "4,860.00", "pay_status": "on_account", "new_supplier": "Northside Lumber",
    }
    assert owner.post("/expenses", shared).status_code == 200
    # A cost for one house only.
    one_house = {
        "date": PAST.isoformat(), "project_id": str(project.id), "house_id": str(houses[1].id),
        "category_id": "1", "amount": "380", "pay_status": "paid", "method": "debit",
    }
    assert owner.post("/expenses", one_house).status_code == 200

    supplier = db.scalar(select(Supplier))
    assert supplier_balances(db)[supplier.id]["balance"] == 486000
    totals = project_totals(db)[project.id]
    assert totals["expenses"] == 524000 and totals["profit"] == 2400000 - 524000

    # House by house: the one-house cost is that house's own; the delivery is split equally.
    finance = owner.get(f"/project/{project.id}/finance").text
    assert "$380.00" in finance and "$1,620.00" in finance and "All houses" in finance
    rows = house_finance(db, project)["rows"]
    assert [r["own_cost"] for r in rows] == [0, 38000, 0]
    assert [r["shared_cost"] for r in rows] == [162000] * 3
    assert sum(r["cost"] for r in rows) == totals["cost"]


def test_single_fence_and_other_project_need_a_name(owner, db):
    assert owner.post("/projects/fence/new", {"fence_type": "single"}).status_code == 400
    assert owner.post("/projects/fence/new", {"fence_type": "multiple", "subdivision_name": "X"}).status_code == 400
    assert owner.post("/projects/other/new", {}).status_code == 400
    assert count(db, Project) == 0

    owner.post("/projects/fence/new", {"fence_type": "single", "house_name": "14 Birch Lane"})
    owner.post("/projects/other/new", {"project_name": "Miller deck", "price": "12500"})
    names = {(p.section, p.fence_type, p.name) for p in db.scalars(select(Project))}
    assert names == {("fence", "single", "14 Birch Lane"), ("other", None, "Miller deck")}


def test_house_must_belong_to_the_project(owner, db):
    owner.post("/projects/fence/new", {"fence_type": "multiple", "subdivision_name": "A", "house_numbers": "1"})
    owner.post("/projects/other/new", {"project_name": "Deck"})
    house = db.scalar(select(House))
    deck = db.scalar(select(Project).where(Project.name == "Deck"))
    other_multi = owner.post("/projects/fence/new", {"fence_type": "multiple", "subdivision_name": "B", "house_numbers": "9"})
    assert other_multi.status_code == 200
    b = db.scalar(select(Project).where(Project.name == "B"))
    bad = owner.post("/expenses", {
        "date": PAST.isoformat(), "project_id": str(b.id), "house_id": str(house.id),
        "category_id": "1", "amount": "10",
    })
    assert bad.status_code == 400 and "not part of the chosen project" in bad.text
    # On a project without houses the house is simply ignored.
    ok = owner.post("/expenses", {
        "date": PAST.isoformat(), "project_id": str(deck.id), "house_id": str(house.id),
        "category_id": "1", "amount": "10", "method": "debit",
    })
    assert ok.status_code == 200 and db.scalar(select(Expense)).house_id is None


# ---------- expenses ----------

def test_duplicate_warning_then_save_anyway(owner, db):
    data = {"date": PAST.isoformat(), "category_id": "8", "amount": "126.48", "description": "Fuel", "method": "debit"}
    owner.post("/expenses", data)
    warned = owner.post("/expenses", data)
    assert "already saved" in warned.text and count(db, Expense) == 1
    owner.post("/expenses", {**data, "confirm_duplicate": "1"})
    assert count(db, Expense) == 2


def test_retried_submit_saves_once(owner, db):
    data = {"date": PAST.isoformat(), "category_id": "8", "amount": "50", "form_token": "same-token", "method": "cash"}
    owner.post("/expenses", data)
    again = owner.post("/expenses", {**data, "confirm_duplicate": "1"})
    assert "already saved" in again.text and count(db, Expense) == 1


def test_on_account_needs_supplier_and_return_is_negative(owner, db):
    base = {"date": PAST.isoformat(), "category_id": "1", "amount": "100"}
    refused = owner.post("/expenses", {**base, "pay_status": "on_account"})
    assert refused.status_code == 400 and "needs a supplier" in refused.text
    owner.post("/expenses", {**base, "pay_status": "on_account", "new_supplier": "Yard"})
    owner.post("/expenses", {**base, "amount": "40", "pay_status": "on_account", "new_supplier": "yard", "is_return": "1"})
    assert count(db, Supplier) == 1  # 'yard' matched 'Yard'
    supplier = db.scalar(select(Supplier))
    assert supplier_balances(db)[supplier.id]["balance"] == 6000


def test_void_keeps_the_row_and_drops_it_from_totals(owner, db):
    owner.post("/projects/other/new", {"project_name": "Deck", "price": "1000"})
    project = db.scalar(select(Project))
    owner.post("/expenses", {"date": PAST.isoformat(), "project_id": str(project.id), "category_id": "1", "amount": "300", "method": "debit"})
    expense = db.scalar(select(Expense))
    assert project_totals(db)[project.id]["profit"] == 70000

    assert "Give a reason" in owner.post(f"/expenses/{expense.id}/void", {}).text
    owner.post(f"/expenses/{expense.id}/void", {"reason": "Entered twice"})
    db.expire_all()
    assert count(db, Expense) == 1 and db.scalar(select(Expense)).void_reason == "Entered twice"
    assert project_totals(db)[project.id]["profit"] == 100000
    assert db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == "void")) == 1


def test_edit_expense(owner, db):
    owner.post("/expenses", {"date": PAST.isoformat(), "category_id": "8", "amount": "50", "method": "debit"})
    expense = db.scalar(select(Expense))
    assert owner.get(f"/expenses/{expense.id}/edit").status_code == 200
    edit_url = f"/expenses/{expense.id}"
    # Details that move no balance can change freely: the category, the description, the note.
    owner.post(edit_url, {"date": PAST.isoformat(), "category_id": "9", "amount": "50", "method": "debit",
                          "description": "Diesel", "note": "For the truck"})
    db.expire_all()
    updated = db.scalar(select(Expense))
    assert (updated.amount_cents, updated.category_id, updated.method, updated.description) == (5000, 9, "debit", "Diesel")
    assert count(db, ExpenseEdit) == 0

    # A new amount needs a reason; without one nothing is saved.
    new_amount = {"date": PAST.isoformat(), "category_id": "9", "amount": "75.25", "method": "debit"}
    refused = owner.post(edit_url, new_amount)
    assert refused.status_code == 400 and "Say why the expense is being changed" in refused.text
    db.expire_all()
    assert db.scalar(select(Expense)).amount_cents == 5000

    # With a reason it is saved, and the reason sits under the expense in every list.
    owner.post(edit_url, {**new_amount, "reason": "Receipt said 75.25"})
    db.expire_all()
    assert db.scalar(select(Expense)).amount_cents == 7525
    listing = owner.get("/expenses").text
    assert "amount $50.00 to $75.25" in listing and "Reason: Receipt said 75.25" in listing
    assert count(db, ExpenseEdit) == 1

    # So does a new date, a new way of paying, or paid now against on account: each of
    # them decides which balance the expense counts in.
    earlier = (PAST - timedelta(days=2)).isoformat()
    for change in ({"date": earlier}, {"method": "cash"}, {"pay_status": "on_account", "new_supplier": "Yard"}):
        refused = owner.post(edit_url, {**new_amount, **change})
        assert refused.status_code == 400 and "Say why the expense is being changed" in refused.text, change
    db.expire_all()
    kept = db.scalar(select(Expense))
    assert (kept.date, kept.method, kept.pay_status) == (PAST, "debit", "paid") and count(db, ExpenseEdit) == 1
    owner.post(edit_url, {**new_amount, "date": earlier, "method": "cash", "reason": "Paid from the till, two days before"})
    listing = owner.get("/expenses").text
    assert f"date {PAST:%b} {PAST.day}, {PAST.year} to " in listing and "paid by Debit card to Cash" in listing
    assert "Reason: Paid from the till, two days before" in listing
    owner.post(edit_url, {**new_amount, "date": earlier, "pay_status": "on_account", "new_supplier": "Yard",
                          "reason": "It went on the account"})
    db.expire_all()
    moved = db.scalar(select(Expense))
    assert (moved.pay_status, moved.method) == ("on_account", None) and count(db, ExpenseEdit) == 3
    assert "paid now by Cash to on account" in owner.get("/expenses").text
    for statement in ("DELETE FROM expense_edits", "UPDATE expense_edits SET note = 'x'"):
        with pytest.raises(IntegrityError):
            db.execute(text(statement))
        db.rollback()


# ---------- labour ----------

def _worker(owner, db, name="Sam Ortiz", rate="200.01"):
    owner.post("/workers", {"name": name, "day_rate": rate})
    return db.scalar(select(Worker).where(Worker.name == name))


def test_half_day_pay_and_worker_balance(owner, db):
    worker = _worker(owner, db)
    owner.post("/schedule/cell", {"worker_id": str(worker.id), "date": PAST.isoformat(), "project_id": "general"})
    entry = db.scalar(select(WorkDay))
    assert (entry.status, entry.half_days, entry.pay_cents) == ("planned", 2, None)

    owner.post(f"/schedule/day/{entry.id}", {"action": "full"})
    db.expire_all()
    assert (entry.status, entry.pay_cents) == ("worked", 20001)

    owner.post(f"/schedule/day/{entry.id}", {"action": "half"})  # the owner changes it to a half day
    db.expire_all()
    assert (entry.half_days, entry.pay_cents) == (1, 10001)
    assert worker_balances(db)[worker.id]["balance"] == 10001

    # A later rate change does not touch a day already confirmed.
    owner.post(f"/workers/{worker.id}", {"name": worker.name, "day_rate": "300", "active": "1"})
    db.expire_all()
    assert entry.rate_cents == 20001 and entry.pay_cents == 10001

    # Paying more than is owed leaves the worker paid ahead.
    owner.post(f"/workers/{worker.id}/payments", {"date": TODAY.isoformat(), "amount": "150", "method": "cash"})
    assert worker_balances(db)[worker.id]["balance"] == 10001 - 15000
    assert "Paid ahead" in owner.get(f"/workers/{worker.id}").text


def test_one_full_day_per_worker_per_date(owner, db):
    worker = _worker(owner, db)
    cell = {"worker_id": str(worker.id), "date": PAST.isoformat(), "project_id": "general"}
    owner.post("/schedule/cell", cell)
    refused = owner.post("/schedule/cell", cell)
    assert "already has a full day" in refused.text and count(db, WorkDay) == 1

    # Make it a half day and the other half becomes free, on a second project.
    first = db.scalar(select(WorkDay))
    owner.post(f"/schedule/day/{first.id}", {"action": "half"})
    owner.post("/schedule/cell", cell)
    days = db.scalars(select(WorkDay).order_by(WorkDay.id)).all()
    assert [d.half_days for d in days] == [1, 1]
    # The second half cannot be stretched back to a full day.
    blocked = owner.post(f"/schedule/day/{days[1].id}", {"action": "full"})
    assert "only be a half day" in blocked.text


def test_absent_undo_remove_and_future_days(owner, db):
    worker = _worker(owner, db)
    future = TODAY + timedelta(days=3)
    owner.post("/schedule/cell", {"worker_id": str(worker.id), "date": future.isoformat(), "project_id": "general"})
    entry = db.scalar(select(WorkDay))
    owner.post(f"/schedule/day/{entry.id}", {"action": "half"})
    db.expire_all()
    assert (entry.status, entry.half_days, entry.pay_cents) == ("planned", 1, None)  # planned, not paid

    owner.post("/schedule/cell", {"worker_id": str(worker.id), "date": PAST.isoformat(), "project_id": "general"})
    past = db.scalar(select(WorkDay).where(WorkDay.date == PAST))
    owner.post(f"/schedule/day/{past.id}", {"action": "absent"})
    db.expire_all()
    assert (past.status, past.pay_cents) == ("absent", None)
    owner.post(f"/schedule/day/{past.id}", {"action": "full"})
    # A confirmed day is pay owed: it does not go without a reason.
    refused = owner.post(f"/schedule/day/{past.id}", {"action": "remove"})
    assert "needs a reason" in refused.text and count(db, WorkDay) == 2
    owner.post(f"/schedule/day/{past.id}", {"action": "undo"})
    owner.post(f"/schedule/day/{past.id}", {"action": "remove"})
    assert count(db, WorkDay) == 1


def test_plan_a_run_copy_week_and_confirm(owner, db):
    worker = _worker(owner, db)
    last_monday = monday_of(TODAY) - timedelta(days=7)
    owner.post("/schedule/plan", {
        "worker_id": str(worker.id), "project_id": "general",
        "date_from": last_monday.isoformat(), "date_to": (last_monday + timedelta(days=6)).isoformat(),
    })
    assert count(db, WorkDay) == 5  # weekends skipped unless asked for

    owner.post("/schedule/confirm", {"week": last_monday.isoformat()})
    assert worker_balances(db)[worker.id]["earned"] == 5 * 20001

    owner.post("/schedule/copy", {"week": monday_of(TODAY).isoformat()})
    assert count(db, WorkDay) == 10
    owner.post("/schedule/copy", {"week": monday_of(TODAY).isoformat()})
    assert count(db, WorkDay) == 10  # copying twice adds nothing


# ---------- payments ----------

def test_customer_and_supplier_payments(owner, db):
    owner.post("/projects/other/new", {"project_name": "Deck", "price": "12,500"})
    project = db.scalar(select(Project))
    owner.post(f"/project/{project.id}/payments", {"date": TODAY.isoformat(), "amount": "4000", "method": "etransfer"})
    assert project_totals(db)[project.id]["owes"] == 850000
    assert "Enter an amount" in owner.post(f"/project/{project.id}/payments", {"date": TODAY.isoformat()}).text

    payment = db.scalar(select(CustomerPayment))
    owner.post(f"/customer-payments/{payment.id}/void", {"reason": "Cheque bounced"})
    assert project_totals(db)[project.id]["owes"] == 1250000

    owner.post("/suppliers", {"name": "Northside Lumber"})
    supplier = db.scalar(select(Supplier))
    owner.post("/expenses", {
        "date": PAST.isoformat(), "category_id": "1", "amount": "1000",
        "pay_status": "on_account", "supplier_id": str(supplier.id),
    })
    owner.post(f"/suppliers/{supplier.id}/payments", {"date": TODAY.isoformat(), "amount": "600", "method": "cheque"})
    assert supplier_balances(db)[supplier.id] == {"purchased": 100000, "paid": 60000, "balance": 40000}


def test_finance_tab_notes_running_total_and_home_totals(owner, db):
    owner.post("/projects/other/new", {"project_name": "Miller deck", "price": "12,500"})
    owner.post("/projects/fence/new", {"fence_type": "single", "house_name": "14 Birch Lane"})  # no price yet
    deck = db.scalar(select(Project).where(Project.name == "Miller deck"))
    birch = db.scalar(select(Project).where(Project.name == "14 Birch Lane"))

    # Two payments on the project's Finance tab, the first with a note.
    owner.post(f"/project/{deck.id}/payments", {"date": PAST.isoformat(), "amount": "4,000", "method": "cheque", "note": "Deposit, cheque 1042"})
    page = owner.post(f"/project/{deck.id}/payments", {"date": TODAY.isoformat(), "amount": "2500", "method": "cash"})
    assert page.url.path == f"/project/{deck.id}/finance"
    assert "Deposit, cheque 1042" in page.text and "No note" in page.text
    assert page.text.count("$6,500.00") >= 2  # the headline and the latest running total
    assert "$6,000.00</b> still owed" in page.text

    # A note can be added afterwards.
    second = db.scalar(select(CustomerPayment).where(CustomerPayment.amount_cents == 250000))
    page = owner.post(f"/customer-payments/{second.id}/note", {"note": "Second instalment"})
    assert "Second instalment" in page.text and "No note" not in page.text

    # The running total is the sum up to each payment, oldest first.
    rows = db.scalars(select(CustomerPayment).order_by(CustomerPayment.date, CustomerPayment.id)).all()
    assert [r.amount_cents for r in rows] == [400000, 250000]

    # The agreed price can be changed on the Finance tab.
    page = owner.post(f"/project/{deck.id}/price", {"price": "13,000"})
    assert "$6,500.00</b> still owed" in page.text
    assert "not a valid amount" in owner.post(f"/project/{deck.id}/price", {"price": "lots"}).text

    # A payment recorded from Home, choosing the project on the form.
    refused = owner.post("/payments", {"amount": "1000", "date": TODAY.isoformat()})
    assert refused.status_code == 400 and "Choose the project" in refused.text
    bad = owner.post("/payments", {"project_id": str(birch.id), "amount": "", "date": TODAY.isoformat(), "note": "keep me"})
    assert bad.status_code == 400 and "Enter an amount" in bad.text and "keep me" in bad.text
    page = owner.post("/payments", {"project_id": str(birch.id), "amount": "1,000", "date": TODAY.isoformat(), "note": "Paid on site", "method": "cash"})
    assert page.url.path == f"/project/{birch.id}/finance"
    assert "Paid on site" in page.text and "No agreed price has been set" in page.text

    # Home adds everything up across projects.
    home = owner.get("/").text
    assert "Received from clients so far" in home and "$7,500.00" in home
    assert "$13,000.00" in home  # agreed, all projects
    assert "$6,500.00" in home   # still owed by clients
    assert "No agreed price yet" in home  # the fence has payments but no price

    # Voiding a payment takes it back out of every total.
    owner.post(f"/customer-payments/{second.id}/void", {"reason": "Cheque bounced"})
    assert project_totals(db)[deck.id]["received"] == 400000
    assert "$5,000.00" in owner.get("/").text


def test_changing_a_payment_needs_a_reason_and_keeps_the_history(owner, db):
    owner.post("/projects/other/new", {"project_name": "Miller deck", "price": "12,500"})
    deck = db.scalar(select(Project))
    owner.post(f"/project/{deck.id}/payments", {"date": PAST.isoformat(), "amount": "4000", "method": "cheque", "note": "Deposit"})
    payment = db.scalar(select(CustomerPayment))
    edit_url = f"/customer-payments/{payment.id}/edit"
    assert owner.get(edit_url).status_code == 200
    same = {"date": PAST.isoformat(), "method": "cheque", "note": "Deposit"}

    # Changing the amount without saying why is refused, and nothing is saved.
    refused = owner.post(edit_url, {**same, "amount": "4500"})
    assert refused.status_code == 400 and "Say why the payment is being changed" in refused.text
    assert project_totals(db)[deck.id]["received"] == 400000

    # With a reason it is saved, and the reason sits under the payment with old and new figures.
    page = owner.post(edit_url, {**same, "amount": "4,500", "reason": "Cheque was for more"})
    assert page.url.path == f"/project/{deck.id}/finance"
    assert "amount $4,000.00 to $4,500.00" in page.text
    assert "Reason: Cheque was for more" in page.text
    assert project_totals(db)[deck.id]["received"] == 450000
    assert count(db, CustomerPaymentEdit) == 1

    # A second change is added below the first; both stay.
    page = owner.post(edit_url, {**same, "amount": "4500", "method": "etransfer", "reason": "Was an e-transfer"})
    assert "paid by Cheque to E-transfer" in page.text and "Reason: Cheque was for more" in page.text
    assert count(db, CustomerPaymentEdit) == 2

    # Changing only the note needs no reason and adds no history.
    now = {"date": PAST.isoformat(), "method": "etransfer", "amount": "4500"}
    assert "Note saved" in owner.post(edit_url, {**now, "note": "Deposit, first half"}).text
    assert "Nothing was changed" in owner.post(edit_url, {**now, "note": "Deposit, first half"}).text
    assert count(db, CustomerPaymentEdit) == 2

    # The history cannot be rewritten, even straight in the database.
    for statement in ("DELETE FROM customer_payment_edits", "UPDATE customer_payment_edits SET note = 'x'"):
        with pytest.raises(IntegrityError):
            db.execute(text(statement))
        db.rollback()

    # A voided payment can no longer be changed.
    owner.post(f"/customer-payments/{payment.id}/void", {"reason": "Bounced"})
    assert "A voided payment cannot be changed" in owner.post(edit_url, {**now, "amount": "1", "reason": "x"}).text
    assert "A voided payment cannot be changed" in owner.get(edit_url).text


def test_house_by_house_finance(owner, db):
    owner.post("/projects/fence/new", {
        "fence_type": "multiple", "subdivision_name": "Maple Grove",
        "house_numbers": "10, 9, 12A", "price": "8,000",
    })
    owner.post("/projects/fence/new", {"fence_type": "multiple", "subdivision_name": "Other Street", "house_numbers": "1"})
    grove = db.scalar(select(Project).where(Project.name == "Maple Grove"))
    stranger = db.scalar(select(House).join(Project).where(Project.name == "Other Street"))
    by_number = {h.house_number: h for h in grove.houses}
    finance_url = f"/project/{grove.id}/finance"

    # Houses are listed in house-number order, not the order they were typed.
    assert [r["house"].house_number for r in house_finance(db, grove)["rows"]] == ["9", "10", "12A"]

    # Each house has its own customer and its own price.
    page = owner.post(f"/houses/{by_number['9'].id}", {"customer_name": "R. Patel", "customer_phone": "555-0131", "price": "8,500"})
    assert page.url.path == finance_url and "R. Patel" in page.text
    assert "not a valid amount" in owner.post(f"/houses/{by_number['10'].id}", {"price": "lots"}).text
    assert project_totals(db)[grove.id]["price"] == 850000 + 800000 + 800000

    # A payment is added on the house's own row, and counts for that house only.
    page = owner.post(f"/houses/{by_number['9'].id}/payments", {"date": PAST.isoformat(), "amount": "2,000", "method": "cheque", "note": "Deposit"})
    assert "recorded for house 9" in page.text and "Deposit" in page.text
    owner.post(f"/houses/{by_number['9'].id}/payments", {"date": TODAY.isoformat(), "amount": "1500", "method": "cash"})
    owner.post(f"/houses/{by_number['12A'].id}/payments", {"date": TODAY.isoformat(), "amount": "8000", "note": "Paid in full", "method": "etransfer"})
    assert "Enter an amount" in owner.post(f"/houses/{by_number['10'].id}/payments", {"date": TODAY.isoformat()}).text
    rows = {r["house"].house_number: r for r in house_finance(db, grove)["rows"]}
    assert (rows["9"]["received"], rows["9"]["pending"], rows["9"]["paid_count"]) == (350000, 500000, 2)
    assert (rows["10"]["received"], rows["10"]["pending"]) == (0, 800000)
    assert (rows["12A"]["received"], rows["12A"]["pending"]) == (800000, 0)
    assert [e["running"] for e in rows["9"]["payments"]] == [350000, 200000]  # newest first
    totals = project_totals(db)[grove.id]
    assert (totals["received"], totals["owes"]) == (1150000, 2450000 - 1150000)

    # A payment must name a house of this project, wherever it is entered.
    assert "Add the payment on the house it is for" in owner.post(f"/project/{grove.id}/payments", {"date": TODAY.isoformat(), "amount": "50"}).text
    base = {"project_id": str(grove.id), "amount": "500", "date": TODAY.isoformat(), "method": "etransfer"}
    for bad in ({}, {"house_id": str(stranger.id)}):
        refused = owner.post("/payments", {**base, **bad})
        assert refused.status_code == 400 and "Choose the house this payment is for" in refused.text
    page = owner.post("/payments", {**base, "house_id": str(by_number["10"].id), "note": "From Home"})
    assert page.url.path == finance_url and "house 10" in page.text
    assert house_finance(db, grove)["rows"][1]["received"] == 50000

    # Costs: a house's own expenses stay with it; everything else is split to the cent.
    owner.post("/expenses", {"date": PAST.isoformat(), "project_id": str(grove.id), "category_id": "1", "amount": "100.00", "method": "debit"})
    owner.post("/expenses", {"date": PAST.isoformat(), "project_id": str(grove.id), "house_id": str(by_number["10"].id), "category_id": "2", "amount": "40", "method": "debit"})
    worker = _worker(owner, db, rate="200")
    owner.post("/schedule/cell", {"worker_id": str(worker.id), "date": PAST.isoformat(), "project_id": str(grove.id)})
    owner.post(f"/schedule/day/{db.scalar(select(WorkDay.id))}", {"action": "full"})
    rows = house_finance(db, grove)["rows"]
    assert [r["own_cost"] for r in rows] == [0, 4000, 0]
    assert [r["shared_cost"] for r in rows] == [10000, 10000, 10000]  # (100.00 + 200.00) / 3
    assert sum(r["cost"] for r in rows) == project_totals(db)[grove.id]["cost"] == 34000
    assert rows[0]["profit"] == 850000 - 10000
    # An amount that does not divide evenly still adds up exactly.
    owner.post("/expenses", {"date": PAST.isoformat(), "project_id": str(grove.id), "category_id": "1", "amount": "0.02", "method": "debit"})
    rows = house_finance(db, grove)["rows"]
    assert [r["shared_cost"] for r in rows] == [10001, 10001, 10000]
    assert sum(r["cost"] for r in rows) == project_totals(db)[grove.id]["cost"]

    # The same price can be put on every house at once.
    page = owner.post(f"/project/{grove.id}/house-prices", {"price": "7,000"})
    assert "for all 3 houses" in page.text
    assert project_totals(db)[grove.id]["price"] == 2100000
    assert "Set the agreed price on each house" in owner.post(f"/project/{grove.id}/price", {"price": "1"}).text

    # A payment saved against the whole project earlier can be given to a house, once.
    db.add(CustomerPayment(project_id=grove.id, date=PAST, amount_cents=30000, note="Old entry"))
    db.commit()
    old = db.scalar(select(CustomerPayment).where(CustomerPayment.note == "Old entry"))
    assert "Payments not yet given to a house" in owner.get(finance_url).text
    assert "Choose one of this project" in owner.post(f"/customer-payments/{old.id}/house", {"house_id": str(stranger.id)}).text
    page = owner.post(f"/customer-payments/{old.id}/house", {"house_id": str(by_number["12A"].id)})
    assert "Payment moved to house 12A" in page.text and "Payments not yet given to a house" not in page.text
    assert "Choose one of this project" in owner.post(f"/customer-payments/{old.id}/house", {"house_id": str(by_number["9"].id)}).text

    # The other pages still work for a project with houses.
    for url in (f"/project/{grove.id}", f"/project/{grove.id}/edit", "/payments/new", "/", "/projects/fence", "/reports"):
        assert owner.get(url).status_code == 200, url
    first = db.scalar(select(CustomerPayment).where(CustomerPayment.house_id == by_number["9"].id).order_by(CustomerPayment.id))
    assert "Maple Grove, house 9" in owner.get(f"/customer-payments/{first.id}/edit").text


def test_older_database_is_upgraded_in_place(tmp_path):
    """A database made before houses had customers and prices gains the new columns,
    keeps every row, and is copied aside first."""
    import sqlite3

    from sqlalchemy.orm import Session

    from app import migrations
    from app.db import init_db, make_engine

    path = tmp_path / "ridge.db"
    old = sqlite3.connect(path)
    old.executescript(
        """
        CREATE TABLE projects (id INTEGER NOT NULL PRIMARY KEY, section TEXT NOT NULL, fence_type TEXT,
            name TEXT NOT NULL, customer_name TEXT NOT NULL, customer_phone TEXT NOT NULL, price_cents INTEGER,
            status TEXT NOT NULL, started_on TEXT, finished_on TEXT, note TEXT NOT NULL, created_at TEXT NOT NULL) STRICT;
        CREATE TABLE houses (id INTEGER NOT NULL PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id),
            house_number TEXT NOT NULL, note TEXT NOT NULL) STRICT;
        CREATE TABLE customer_payments (id INTEGER NOT NULL PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id),
            date TEXT NOT NULL, amount_cents INTEGER NOT NULL, method TEXT, note TEXT NOT NULL,
            voided_at TEXT, void_reason TEXT, created_at TEXT NOT NULL) STRICT;
        CREATE TABLE quotes (id INTEGER NOT NULL PRIMARY KEY, number TEXT NOT NULL UNIQUE, date TEXT NOT NULL,
            address TEXT NOT NULL, city TEXT NOT NULL, comments TEXT NOT NULL, created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL) STRICT;
        INSERT INTO quotes VALUES (1, '68029', '2026-01-06', '12 Example Street', '', '', '2026-01-06T00:00:00Z', '2026-01-06T00:00:00Z');
        CREATE TABLE settings (key TEXT NOT NULL PRIMARY KEY, value TEXT NOT NULL) STRICT;
        INSERT INTO settings VALUES ('quote_next_number', '68030'), ('quote_templates_seed', '2'),
            ('quote_comments', '1. Quote valid for 30 days.' || char(10) || '4. Quote valid for seven days and any changes are subject to additional fees.');
        CREATE TABLE quote_categories (id INTEGER NOT NULL PRIMARY KEY, name TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,
            position INTEGER NOT NULL) STRICT;
        INSERT INTO quote_categories VALUES (1, 'Pavilion', 'items', 0), (2, 'Fence', 'items', 1);
        INSERT INTO projects VALUES (1, 'fence', 'multiple', 'Maple Grove', '', '', 2400000, 'active', NULL, NULL, '', '2026-01-01T00:00:00Z');
        INSERT INTO houses VALUES (1, 1, '101', ''), (2, 1, '103', '');
        INSERT INTO customer_payments VALUES (1, 1, '2026-01-05', 800000, 'cheque', 'Deposit', NULL, NULL, '2026-01-05T00:00:00Z');
        """
    )
    old.commit()
    old.close()

    engine = make_engine(path)
    init_db(engine)
    init_db(engine)  # a second start changes nothing
    with Session(engine) as session:
        assert session.execute(text("PRAGMA user_version")).scalar() == migrations.LATEST
        houses = session.scalars(select(House).order_by(House.id)).all()
        assert [(h.house_number, h.customer_name, h.price_cents) for h in houses] == [("101", "", None), ("103", "", None)]
        payment = session.scalar(select(CustomerPayment))
        assert (payment.amount_cents, payment.note, payment.house_id) == (800000, "Deposit", None)
        # The old whole-project payment shows up waiting to be given to a house.
        project = session.get(Project, 1)
        assert [p.id for p in house_finance(session, project)["unassigned"]] == [1]
        # Quote settings that came from the sample quote are cleaned up, once.
        stored = dict(session.execute(text("SELECT key, value FROM settings WHERE key LIKE 'quote_%'")).all())
        assert stored["quote_next_number"] == ""
        assert stored["quote_comments"] == "1. Quote valid for 30 days.\n4. Any changes are subject to additional fees."
        # A quote written before layouts and HST existed is a project quote without HST.
        from app.models import Quote

        old_quote = session.scalar(select(Quote))
        assert (old_quote.number, old_quote.layout, old_quote.tax_rate_bp, old_quote.customer_name) == ("68029", "sections", None, "")
        # Categories made before they could carry comments: Fence is given its own, once;
        # the others have none and go on using the usual comments.
        own = dict(session.execute(text("SELECT name, comments FROM quote_categories")).all())
        assert own["Pavilion"] == "" and own["Fence"].startswith("1. Pressure treated wood")
    engine.dispose()
    assert (tmp_path / "ridge.db.before-step-2").exists()

    # A brand-new database is created at the latest step and needs no copy.
    fresh = make_engine(tmp_path / "new" / "ridge.db") if (tmp_path / "new").mkdir() is None else None
    init_db(fresh)
    with Session(fresh) as session:
        assert session.execute(text("PRAGMA user_version")).scalar() == migrations.LATEST
    fresh.dispose()
    assert not list((tmp_path / "new").glob("*.before-step-*"))


def test_worker_and_supplier_payments_change_the_same_way(owner, db):
    worker = _worker(owner, db, rate="200")
    owner.post("/suppliers", {"name": "Northside Lumber"})
    supplier = db.scalar(select(Supplier))
    owner.post(f"/workers/{worker.id}/payments", {"date": PAST.isoformat(), "amount": "700", "method": "cash", "note": "Week 1"})
    owner.post(f"/suppliers/{supplier.id}/payments", {"date": PAST.isoformat(), "amount": "3000", "method": "cheque"})
    cases = [
        (db.scalar(select(WorkerPayment)), "worker-payments", f"/workers/{worker.id}", WorkerPaymentEdit,
         lambda: worker_balances(db)[worker.id]["paid"], "cash", "Week 1"),
        (db.scalar(select(SupplierPayment)), "supplier-payments", f"/suppliers/{supplier.id}", SupplierPaymentEdit,
         lambda: supplier_balances(db)[supplier.id]["paid"], "cheque", ""),
    ]
    for payment, prefix, back, edit_model, paid, method, note in cases:
        edit_url = f"/{prefix}/{payment.id}/edit"
        original = payment.amount_cents
        form = owner.get(edit_url)
        assert form.status_code == 200 and 'data-confirm="Change this payment to' in form.text
        same = {"date": PAST.isoformat(), "method": method, "note": note}

        refused = owner.post(edit_url, {**same, "amount": "850"})
        assert refused.status_code == 400 and "Say why the payment is being changed" in refused.text
        assert paid() == original and count(db, edit_model) == 0

        page = owner.post(edit_url, {**same, "amount": "850", "reason": "Counted the cash again"})
        assert page.url.path == back
        assert "to $850.00" in page.text and "Reason: Counted the cash again" in page.text
        assert paid() == 85000 and count(db, edit_model) == 1

        assert "Nothing was changed" in owner.post(edit_url, {**same, "amount": "850"}).text
        assert "Note saved" in owner.post(edit_url, {**same, "amount": "850", "note": "Paid Friday"}).text
        assert count(db, edit_model) == 1

        table = edit_model.__tablename__
        for statement in (f"DELETE FROM {table}", f"UPDATE {table} SET note = 'x'"):
            with pytest.raises(IntegrityError):
                db.execute(text(statement))
            db.rollback()

        owner.post(f"/{prefix}/{payment.id}/void", {"reason": "Entered by mistake"})
        assert "A voided payment cannot be changed" in owner.get(edit_url).text
        assert "A voided payment cannot be changed" in owner.post(edit_url, {**same, "amount": "1", "reason": "x"}).text


def test_every_money_entry_asks_before_saving(owner, db):
    """Each form that saves or changes an amount carries a confirmation question."""
    seed_demo_data(db, TODAY)
    db.commit()
    project = db.scalar(select(Project).where(Project.name == "Miller deck"))
    houses = db.scalar(select(Project).where(Project.name == "Maple Grove"))
    worker = db.scalar(select(Worker))
    supplier = db.scalar(select(Supplier))
    expense = db.scalar(select(Expense))
    payment = db.scalar(select(CustomerPayment))
    last_week = (TODAY - timedelta(days=7)).isoformat()
    # The sample crew works Monday to Friday, and Home offers its confirm buttons only
    # for people planned today. So that this passes on a weekend too, plan one for today.
    if db.scalar(select(func.count()).select_from(WorkDay).where(WorkDay.date == TODAY)) == 0:
        plan_day(db, worker, project.id, TODAY)
        db.commit()
    expected = {
        f"/project/{project.id}/finance": [
            "Add this payment from the client?", "Change the agreed price for", "Void this payment of",
        ],
        f"/project/{houses.id}/finance": [
            "Add this payment?", "Set the same agreed price on every house?", "Save house", "Void this payment of",
        ],
        "/payments/new": ["Add this payment from the client?"],
        f"/customer-payments/{payment.id}/edit": ["Change this payment for"],
        f"/worker-payments/{db.scalar(select(WorkerPayment.id))}/edit": ["Change this payment to"],
        f"/supplier-payments/{db.scalar(select(SupplierPayment.id))}/edit": ["Change this payment to"],
        "/expenses/new": ["Save this expense?"],
        f"/expenses/{expense.id}/edit": ["Save the changes to this expense?"],
        f"/project/{project.id}/expenses": ["Void this expense of"],
        "/expenses": ["Void this expense of"],
        "/workers": ["Add this worker?"],
        f"/workers/{worker.id}": ["Record this payment to", "Save these details for", "Void this payment of"],
        f"/suppliers/{supplier.id}": ["Record this payment to", "Void this payment of"],
        "/projects/other/new": ["Create this project?"],
        f"/project/{project.id}/edit": ["Save the changes to"],
        f"/schedule?week={last_week}": [
            "Confirm a full day worked?", "Confirm a half day worked?", "Mark as absent?", "Put this day back to planned?",
        ],
        "/": ["Confirm a full day worked?", "Confirm a half day worked?", "Mark as absent?"],
    }
    for url, questions in expected.items():
        html = owner.get(url).text
        assert 'id="confirm"' in html, f"{url} has no confirmation dialog"
        for question in questions:
            assert f'data-confirm="{question}' in html, f"{url} is missing: {question}"


# ---------- everything renders ----------

def test_every_page_renders_with_data(owner, db):
    seed_demo_data(db, TODAY)
    db.commit()
    project_ids = db.scalars(select(Project.id)).all()
    urls = [
        "/", "/projects/fence", "/projects/other", "/projects/fence/new", "/projects/other/new",
        "/expenses", "/expenses?scope=general", "/expenses?voided=1&q=fuel&from=2020-01-01",
        "/expenses/new", f"/expenses/new?project_id={project_ids[1]}",
        f"/expenses/{db.scalar(select(Expense.id))}/edit",
        "/schedule", f"/schedule?week={(TODAY - timedelta(days=7)).isoformat()}", "/schedule?week=junk",
        "/workers", f"/workers/{db.scalar(select(Worker.id))}",
        "/suppliers", f"/suppliers/{db.scalar(select(Supplier.id))}",
        "/reports", "/reports?from=2020-01-01&to=2030-01-01", "/settings",
        "/payments/new", f"/payments/new?project_id={project_ids[0]}",
        f"/customer-payments/{db.scalar(select(CustomerPayment.id))}/edit",
        *[f"/project/{pid}{tab}" for pid in project_ids for tab in ("", "/finance", "/expenses", "/labour", "/edit")],
    ]
    for url in urls:
        response = owner.get(url)
        assert response.status_code == 200, f"{url} -> {response.status_code}"
        assert "csrf_token" in response.text

    for name in ("expenses", "work-days", "payments", "projects"):
        export = owner.get(f"/export/{name}.csv?from=2020-01-01&to=2030-01-01")
        assert export.status_code == 200 and export.headers["content-type"].startswith("text/csv")
        assert len(export.text.splitlines()) > 3
    assert owner.get("/export/nope.csv").status_code == 404
    assert owner.get("/project/99999").status_code == 404

    # The demo data hangs together: every balance is the sum of its entries.
    grove = db.scalar(select(Project).where(Project.name == "Maple Grove"))
    totals = project_totals(db)[grove.id]
    assert totals["expenses"] == 486000 + 115000 + 61240 + 38000 - 21500
    assert totals["owes"] == 2400000 - 800000
    assert totals["profit"] == 2400000 - totals["expenses"] - totals["labour"]


def test_settings_categories_and_password(owner, db):
    owner.post("/settings/business", {"business_name": "Rock Ridge"})
    assert "Rock Ridge" in owner.get("/").text
    owner.post("/settings/categories", {"name": "Gravel"})
    assert "Gravel" in owner.get("/expenses/new").text
    assert "already exists" in owner.post("/settings/categories", {"name": "gravel"}).text

    wrong = owner.post("/settings/password", {"current": "not-the-password", "new": "x" * 20, "confirm": "x" * 20})
    assert "current password is wrong" in wrong.text
    short = owner.post("/settings/password", {"current": TEST_PASSWORD, "new": "short", "confirm": "short"})
    assert "at least 14 characters" in short.text


def test_logout_everywhere(owner):
    response = owner.post("/settings/logout-all", follow_redirects=False)
    assert response.status_code == 303
    assert owner.get("/", follow_redirects=False).headers["location"] == "/login"


# ---------- the database protects itself ----------

def test_database_refuses_what_the_app_should_never_do(owner, db):
    owner.post("/expenses", {"date": PAST.isoformat(), "category_id": "8", "amount": "50", "method": "debit"})
    worker = _worker(owner, db)
    owner.post("/schedule/cell", {"worker_id": str(worker.id), "date": PAST.isoformat(), "project_id": "general"})
    owner.post(f"/schedule/day/{db.scalar(select(WorkDay.id))}", {"action": "full"})
    owner.post(f"/workers/{worker.id}/payments", {"date": TODAY.isoformat(), "amount": "10", "method": "cash"})
    assert count(db, WorkerPayment) == 1
    for statement in (
        "DELETE FROM expenses",
        "DELETE FROM worker_payments",
        "DELETE FROM work_days",
        "DELETE FROM audit_log",
        "UPDATE audit_log SET action = 'x'",
        "UPDATE expenses SET amount_cents = 0",
        "UPDATE work_days SET half_days = 3",
        "UPDATE workers SET day_rate_cents = 'lots'",
    ):
        with pytest.raises(IntegrityError):
            db.execute(text(statement))
        db.rollback()
