"""Deleting: the entry goes for good, and a line in the history says what it was."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.cli import seed_demo_data
from app.db import TRIGGERS, init_db, make_engine
from app.models import (
    AuditLog,
    Category,
    CustomerPayment,
    CustomerPaymentEdit,
    Expense,
    ExpenseEdit,
    House,
    Project,
    Quote,
    Supplier,
    SupplierPayment,
    WorkDay,
    Worker,
    WorkerPayment,
)
from app.services import deleting
from app.services.totals import project_totals, supplier_balances, worker_balances
from app.util import today

from .test_quotes import FENCE, quote_form

TODAY = today("America/Toronto")
PAST = TODAY - timedelta(days=1)


def count(db, model, *where) -> int:
    return db.scalar(select(func.count()).select_from(model).where(*where))


def deleted(db) -> list[AuditLog]:
    return list(db.scalars(select(AuditLog).where(AuditLog.action == "delete").order_by(AuditLog.id)))


@pytest.fixture()
def demo(owner, db):
    seed_demo_data(db, TODAY)
    db.commit()
    return owner


def test_delete_an_expense(demo, db):
    owner = demo
    grove = db.scalar(select(Project).where(Project.name == "Maple Grove"))
    expense = db.scalar(select(Expense).where(Expense.description == "Cedar boards and 4x4 posts"))
    eid = expense.id
    back = f"/project/{grove.id}/expenses"
    # Give it a change on record first, to see that goes with it.
    owner.post(f"/expenses/{eid}", {"date": expense.date.isoformat(), "project_id": str(grove.id), "category_id": str(expense.category_id),
                                    "supplier_id": str(expense.supplier_id), "pay_status": "on_account", "amount": "4900",
                                    "description": expense.description, "reason": "Invoice was 4,900"})
    assert count(db, ExpenseEdit) == 1
    before = project_totals(db)[grove.id]["expenses"]
    total = count(db, Expense)

    # The page offers Delete beside Void, and a reason is required.
    assert f'action="/expenses/{eid}/delete"' in owner.get(back).text
    refused = owner.post(f"/expenses/{eid}/delete", {"next": back})
    assert "Say why it is being deleted" in refused.text and count(db, Expense) == total

    done = owner.post(f"/expenses/{eid}/delete", {"next": back, "reason": "Entered on the wrong project"})
    assert done.url.path == back and "Expense of $4,900.00 deleted" in done.text
    db.expire_all()
    assert db.get(Expense, eid) is None and count(db, Expense) == total - 1 and count(db, ExpenseEdit) == 0
    assert project_totals(db)[grove.id]["expenses"] == before - 490000
    assert "Cedar boards" not in owner.get(back).text and "Cedar boards" not in owner.get("/expenses").text

    # What stays: one line in the history, saying what it was and why it went.
    line = deleted(db)[-1]
    assert (line.entity, line.entity_id, line.reason, line.part_of) == ("expenses", eid, "Entered on the wrong project", "")
    for part in ("$4,900.00", "Lumber", "Northside Lumber", "Maple Grove", "Cedar boards and 4x4 posts", "on account"):
        assert part in line.summary, part
    page = owner.get("/history").text
    assert "Cedar boards and 4x4 posts" in page and "Entered on the wrong project" in page and ">Expense<" in page

    # A voided expense can be deleted as well.
    other_id = db.scalar(select(Expense.id).where(Expense.description == "Truck fuel"))
    owner.post(f"/expenses/{other_id}/void", {"reason": "Personal"})
    owner.post(f"/expenses/{other_id}/delete", {"reason": "Not a business cost"})
    db.expire_all()
    assert db.get(Expense, other_id) is None and "was void" in deleted(db)[-1].summary


def test_delete_payments_of_all_three_kinds(demo, db):
    owner = demo
    marco = db.scalar(select(Worker).where(Worker.name == "Marco Silva"))
    lumber = db.scalar(select(Supplier).where(Supplier.name == "Northside Lumber"))
    deck = db.scalar(select(Project).where(Project.name == "Miller deck"))

    # To a worker.
    pay = db.scalar(select(WorkerPayment).where(WorkerPayment.worker_id == marco.id))
    paid = worker_balances(db)[marco.id]["paid"]
    assert "Say why" in owner.post(f"/worker-payments/{pay.id}/delete", {}).text
    done = owner.post(f"/worker-payments/{pay.id}/delete", {"reason": "Paid twice by mistake"})
    assert done.url.path == f"/workers/{marco.id}" and "Payment of $1,200.00 deleted" in done.text
    db.expire_all()
    assert count(db, WorkerPayment, WorkerPayment.worker_id == marco.id) == 0
    assert worker_balances(db)[marco.id]["paid"] == paid - 120000
    assert "$1,200.00 to Marco Silva" in deleted(db)[-1].summary

    # To a supplier.
    pay = db.scalar(select(SupplierPayment))
    owed = supplier_balances(db)[lumber.id]["balance"]
    owner.post(f"/supplier-payments/{pay.id}/delete", {"reason": "Cheque never sent"})
    db.expire_all()
    assert count(db, SupplierPayment) == 0 and supplier_balances(db)[lumber.id]["balance"] == owed + 300000
    assert "$3,000.00 to Northside Lumber" in deleted(db)[-1].summary

    # From a client, with a change on record under it.
    pay = db.scalar(select(CustomerPayment).where(CustomerPayment.project_id == deck.id))
    owner.post(f"/customer-payments/{pay.id}/edit", {"date": pay.date.isoformat(), "amount": "4100", "method": "etransfer",
                                                    "note": "Deposit", "reason": "Was 4,100"})
    assert count(db, CustomerPaymentEdit) == 1
    received = project_totals(db)[deck.id]["received"]
    done = owner.post(f"/customer-payments/{pay.id}/delete", {"reason": "Belongs to another job"})
    assert done.url.path == f"/project/{deck.id}/finance"
    db.expire_all()
    assert count(db, CustomerPayment, CustomerPayment.project_id == deck.id) == 0 and count(db, CustomerPaymentEdit) == 0
    assert project_totals(db)[deck.id]["received"] == received - 410000
    assert "$4,100.00 from client" in deleted(db)[-1].summary and "Miller deck" in deleted(db)[-1].summary

    # All three are in the history, each under its own kind.
    assert [line.entity for line in deleted(db)] == ["worker_payments", "supplier_payments", "customer_payments"]
    assert "Paid twice by mistake" in owner.get("/history?kind=worker_payments").text
    assert "Paid twice by mistake" not in owner.get("/history?kind=supplier_payments").text


def test_delete_work_days(demo, db):
    owner = demo
    sam = db.scalar(select(Worker).where(Worker.name == "Sam Ortiz"))
    worked = db.scalar(select(WorkDay).where(WorkDay.worker_id == sam.id, WorkDay.status == "worked").order_by(WorkDay.id))
    earned = worker_balances(db)[sam.id]["earned"]
    pay, wid = worked.pay_cents, worked.id
    back = f"/workers/{sam.id}"

    # The worker's page offers Delete on each confirmed day; it needs a reason.
    assert f'action="/schedule/day/{wid}"' in owner.get(back).text
    refused = owner.post(f"/schedule/day/{wid}", {"action": "delete", "next": back})
    assert "needs a reason" in refused.text and db.get(WorkDay, wid) is not None
    done = owner.post(f"/schedule/day/{wid}", {"action": "delete", "next": back, "reason": "He was off that day"})
    assert done.url.path == back and "Confirmed day deleted" in done.text
    db.expire_all()
    assert db.get(WorkDay, wid) is None and worker_balances(db)[sam.id]["earned"] == earned - pay
    line = deleted(db)[-1]
    assert line.reason == "He was off that day" and "Sam Ortiz" in line.summary and "worked" in line.summary

    # A day that is only planned carries no pay: it goes with no reason, and is still recorded.
    future = TODAY + timedelta(days=9)
    owner.post("/schedule/cell", {"worker_id": str(sam.id), "date": future.isoformat(), "project_id": "general"})
    planned = db.scalar(select(WorkDay).where(WorkDay.date == future))
    owner.post(f"/schedule/day/{planned.id}", {"action": "remove"})
    db.expire_all()
    assert count(db, WorkDay, WorkDay.date == future) == 0
    assert "planned" in deleted(db)[-1].summary and deleted(db)[-1].reason == ""


def test_a_project_is_deleted_without_losing_anyones_money(demo, db):
    """The case that matters: workers unpaid for days on a project that is then deleted.
    They are still owed. So is the supplier whose lumber went on account."""
    owner = demo
    grove = db.scalar(select(Project).where(Project.name == "Maple Grove"))
    pid, url = grove.id, f"/project/{grove.id}/delete"
    marco = db.scalar(select(Worker).where(Worker.name == "Marco Silva"))
    lumber = db.scalar(select(Supplier).where(Supplier.name == "Northside Lumber"))
    concrete = db.scalar(select(Supplier).where(Supplier.name == "Ready Concrete"))
    owed_before = {
        "marco": worker_balances(db)[marco.id],
        "lumber": supplier_balances(db)[lumber.id]["balance"],
        "concrete": supplier_balances(db)[concrete.id]["balance"],
    }
    assert owed_before["marco"]["balance"] > 0 and owed_before["lumber"] > 0     # both are really owed money
    worked = [d.id for d in db.scalars(select(WorkDay).where(WorkDay.project_id == pid, WorkDay.status == "worked"))]
    planned = count(db, WorkDay, WorkDay.project_id == pid, WorkDay.status != "worked")
    expense_ids = list(db.scalars(select(Expense.id).where(Expense.project_id == pid)))
    all_expenses, all_days = count(db, Expense), count(db, WorkDay)
    assert len(worked) > 5 and len(expense_ids) == 5

    # 1. Clients have paid towards it, so it cannot be deleted at all yet.
    assert f'href="{url}"' in owner.get(f"/project/{pid}/edit").text
    page = owner.get(url).text
    assert "Project Maple Grove cannot be deleted" in page and "Payments from the client" in page and "$8,000.00" in page
    assert "mark it Done instead" in page and 'name="confirm_name"' not in page
    refused = owner.post(url, {"confirm_name": "Maple Grove", "reason": "x"})
    assert refused.status_code == 409 and db.get(Project, pid) is not None
    assert count(db, CustomerPayment, CustomerPayment.project_id == pid) == 4

    # 2. The payments are dealt with one by one, each with its reason.
    for payment_id in list(db.scalars(select(CustomerPayment.id).where(CustomerPayment.project_id == pid))):
        owner.post(f"/customer-payments/{payment_id}/delete", {"reason": "Entered on the wrong project"})
    assert count(db, CustomerPayment, CustomerPayment.project_id == pid) == 0

    # 3. Now the page says what would be kept and what would go.
    page = owner.get(url).text
    assert "Delete Project Maple Grove?" in page
    assert "Confirmed work days" in page and "The workers earned this pay" in page
    assert "<td>Expenses</td>" in page and "$6,787.40" in page and "still owed" in page
    assert "<td>Houses</td>" in page
    wrong = owner.post(url, {"confirm_name": "Maple"})
    assert wrong.status_code == 400 and "Type &#34;Maple Grove&#34; exactly" in wrong.text and db.get(Project, pid) is not None

    done = owner.post(url, {"confirm_name": "  maple   GROVE "})          # no reason needed: no money is deleted
    assert done.url.path == "/projects/fence"
    assert f"Project Maple Grove deleted. Kept: {len(worked)} confirmed work days; 5 expenses." in done.text
    db.expire_all()

    # 4. The project, its houses and its merely planned days are gone.
    assert db.get(Project, pid) is None and count(db, House, House.project_id == pid) == 0
    assert owner.get(f"/project/{pid}").status_code == 404 and "Maple Grove" not in owner.get("/projects/fence").text
    assert count(db, WorkDay) == all_days - planned

    # 5. Nobody's money moved. Every confirmed day and every expense is still there, under General.
    assert worker_balances(db)[marco.id] == owed_before["marco"]
    assert supplier_balances(db)[lumber.id]["balance"] == owed_before["lumber"]
    assert supplier_balances(db)[concrete.id]["balance"] == owed_before["concrete"]
    assert count(db, Expense) == all_expenses
    for expense_id in expense_ids:
        kept = db.get(Expense, expense_id)
        assert (kept.project_id, kept.house_id) == (None, None) and kept.description.endswith("(was under Maple Grove)")
    for day_id in worked:
        assert db.get(WorkDay, day_id).project_id is None and db.get(WorkDay, day_id).status == "worked"
    assert "Cedar boards and 4x4 posts (was under Maple Grove)" in owner.get("/expenses?scope=general").text

    # 6. The history: the project and what went with it, and what was kept. No expense was deleted.
    lines = deleted(db)
    project_line = [line for line in lines if line.entity == "projects"][0]
    assert f"{len(worked)} confirmed work days kept" in project_line.summary and "5 expenses kept" in project_line.summary
    assert len([line for line in lines if line.entity == "houses"]) == 4
    assert all(line.part_of == "Project Maple Grove" for line in lines if line.entity in ("houses", "work_days"))
    assert not [line for line in lines if line.entity == "expenses"]
    assert "House 101 of Maple Grove" in owner.get("/history?q=maple+grove").text


def test_delete_an_empty_project(owner, db):
    owner.post("/projects/other/new", {"project_name": "Entered by mistake"})
    project = db.scalar(select(Project))
    page = owner.get(f"/project/{project.id}/delete").text
    assert "Only the project itself" in page and "Reason (optional)" in page
    done = owner.post(f"/project/{project.id}/delete", {"confirm_name": "entered by mistake"})
    assert "Project Entered by mistake deleted. It is listed in the history." in done.text
    assert count(db, Project) == 0 and len(deleted(db)) == 1


def test_a_worker_or_supplier_with_money_under_them_cannot_be_deleted(demo, db):
    owner = demo
    # A worker who has earned or been paid: refused, with what to do instead.
    marco = db.scalar(select(Worker).where(Worker.name == "Marco Silva"))
    wid, owed = marco.id, worker_balances(db)[marco.id]
    assert f'href="/workers/{wid}/delete"' in owner.get(f"/workers/{wid}").text
    page = owner.get(f"/workers/{wid}/delete").text
    assert "Worker Marco Silva cannot be deleted" in page and "Confirmed work days" in page and "Payments to this worker" in page
    assert "untick Active" in page and 'name="confirm_name"' not in page
    refused = owner.post(f"/workers/{wid}/delete", {"confirm_name": "Marco Silva", "reason": "Left"})
    assert refused.status_code == 409
    db.expire_all()
    assert db.get(Worker, wid) is not None and worker_balances(db)[wid] == owed and deleted(db) == []

    # One who only ever had a day planned goes, and the plan with them.
    owner.post("/workers", {"name": "Temp Hand", "day_rate": "150"})
    temp = db.scalar(select(Worker).where(Worker.name == "Temp Hand"))
    future = TODAY + timedelta(days=11)
    owner.post("/schedule/cell", {"worker_id": str(temp.id), "date": future.isoformat(), "project_id": "general"})
    page = owner.get(f"/workers/{temp.id}/delete").text
    assert "Delete Worker Temp Hand?" in page and "Planned or absent work days" in page
    done = owner.post(f"/workers/{temp.id}/delete", {"confirm_name": "Temp Hand"})
    assert done.url.path == "/workers" and "Worker Temp Hand deleted." in done.text
    db.expire_all()
    assert db.scalar(select(Worker).where(Worker.name == "Temp Hand")) is None and count(db, WorkDay, WorkDay.date == future) == 0
    assert [line.entity for line in deleted(db)] == ["work_days", "workers"]

    # A supplier with purchases or payments: refused. What is owed to it stays exactly as it was.
    lumber = db.scalar(select(Supplier).where(Supplier.name == "Northside Lumber"))
    sid, balance = lumber.id, supplier_balances(db)[lumber.id]["balance"]
    page = owner.get(f"/suppliers/{sid}/delete").text
    assert "Supplier Northside Lumber cannot be deleted" in page and "tick Archived" in page
    assert owner.post(f"/suppliers/{sid}/delete", {"confirm_name": "Northside Lumber"}).status_code == 409
    db.expire_all()
    assert db.get(Supplier, sid) is not None and supplier_balances(db)[sid]["balance"] == balance

    # One with nothing under it but a voided expense goes; the voided expense goes with it.
    owner.post("/suppliers", {"name": "Set Up Twice"})
    spare = db.scalar(select(Supplier).where(Supplier.name == "Set Up Twice"))
    owner.post("/expenses", {"date": PAST.isoformat(), "category_id": "1", "amount": "40", "supplier_id": str(spare.id), "method": "debit"})
    stray = db.scalar(select(Expense.id).where(Expense.supplier_id == spare.id))
    assert owner.post(f"/suppliers/{spare.id}/delete", {"confirm_name": "Set Up Twice"}).status_code == 409
    owner.post(f"/expenses/{stray}/void", {"reason": "Wrong supplier"})
    done = owner.post(f"/suppliers/{spare.id}/delete", {"confirm_name": "set up twice"})
    assert done.url.path == "/suppliers" and "Supplier Set Up Twice deleted." in done.text
    db.expire_all()
    assert db.scalar(select(Supplier).where(Supplier.name == "Set Up Twice")) is None and db.get(Expense, stray) is None


def test_deleting_a_house_keeps_its_payments_and_expenses(demo, db):
    owner = demo
    grove = db.scalar(select(Project).where(Project.name == "Maple Grove"))
    house = db.scalar(select(House).where(House.project_id == grove.id, House.house_number == "103"))
    hid = house.id
    payment_ids = list(db.scalars(select(CustomerPayment.id).where(CustomerPayment.house_id == hid)))
    expense_ids = list(db.scalars(select(Expense.id).where(Expense.house_id == hid)))
    received = project_totals(db)[grove.id]["received"]
    spent = project_totals(db)[grove.id]["expenses"]
    assert len(payment_ids) == 2 and len(expense_ids) == 1

    assert f'href="/houses/{hid}/delete"' in owner.get(f"/project/{grove.id}/finance").text
    page = owner.get(f"/houses/{hid}/delete").text
    assert "Delete House 103 of Maple Grove?" in page and "Payments not yet given to a house" in page and "$4,000.00" in page
    done = owner.post(f"/houses/{hid}/delete", {"confirm_name": "103"})
    assert done.url.path == f"/project/{grove.id}/finance"
    assert "House 103 of Maple Grove deleted. Kept: 2 payments from the client; 1 expense." in done.text
    db.expire_all()

    # The house is gone; the money that was typed on it is not.
    assert db.get(House, hid) is None and count(db, House, House.project_id == grove.id) == 3
    for payment_id in payment_ids:
        kept = db.get(CustomerPayment, payment_id)
        assert (kept.project_id, kept.house_id) == (grove.id, None)
    assert (db.get(Expense, expense_ids[0]).project_id, db.get(Expense, expense_ids[0]).house_id) == (grove.id, None)
    assert project_totals(db)[grove.id]["received"] == received and project_totals(db)[grove.id]["expenses"] == spent
    # They wait on the Finance tab to be given to the right house.
    assert "Payments not yet given to a house" in done.text
    lines = deleted(db)
    assert [line.entity for line in lines] == ["houses"] and "2 payments from the client kept" in lines[0].summary


def test_delete_a_category_and_a_quote(owner, db):
    # An expense category goes only while nothing uses it.
    owner.post("/settings/categories", {"name": "Dump fees"})
    spare = db.scalar(select(Category).where(Category.name == "Dump fees"))
    owner.post("/expenses", {"date": PAST.isoformat(), "category_id": "1", "amount": "50", "method": "debit"})
    used = db.get(Category, 1)
    page = owner.get("/settings").text
    assert f'formaction="/settings/categories/{spare.id}/delete"' in page
    assert f'formaction="/settings/categories/{used.id}/delete"' not in page and "1 expense<" in page
    refused = owner.post(f"/settings/categories/{used.id}/delete")
    assert "cannot be deleted" in refused.text and db.get(Category, used.id) is not None
    assert "Dump fees deleted" in owner.post(f"/settings/categories/{spare.id}/delete").text
    db.expire_all()
    assert db.scalar(select(Category).where(Category.name == "Dump fees")) is None

    # A quote: its history line says which it was and what it came to.
    owner.post("/quotes", quote_form(db, FENCE, number="5465", address="117 Maple street", city="Drayton"))
    quote = db.scalar(select(Quote))
    owner.post(f"/quotes/{quote.id}/delete")
    assert count(db, Quote) == 0
    line = deleted(db)[-1]
    assert line.entity == "quotes" and "Quote #5465" in line.summary and "$5,649.00" in line.summary
    page = owner.get("/history").text
    assert "Quote #5465" in page and "Dump fees" in page and "Expense category" in page


def test_the_database_refuses_a_delete_the_history_does_not_record(demo, db):
    """The app always writes the history line first. If anything else tried to remove a
    money entry without one, the database itself would stop it."""
    for statement in (
        "DELETE FROM expenses WHERE id = (SELECT min(id) FROM expenses)",
        "DELETE FROM customer_payments",
        "DELETE FROM worker_payments",
        "DELETE FROM supplier_payments",
        "DELETE FROM work_days WHERE status = 'worked'",
    ):
        with pytest.raises(IntegrityError):
            db.execute(text(statement))
        db.rollback()
    # The history itself can be added to, never changed or removed.
    expense = db.scalar(select(Expense))
    demo.post(f"/expenses/{expense.id}/delete", {"reason": "Test"})
    for statement in ("DELETE FROM audit_log", "UPDATE audit_log SET summary = 'x'", "UPDATE audit_log SET reason = ''"):
        with pytest.raises(IntegrityError):
            db.execute(text(statement))
        db.rollback()
    assert len(deleted(db)) == 1


def test_history_page(demo, db, anon):
    owner = demo
    assert "Nothing has been deleted yet" in owner.get("/history").text
    for expense in db.scalars(select(Expense).order_by(Expense.id).limit(3)).all():
        owner.post(f"/expenses/{expense.id}/delete", {"reason": f"Reason {expense.id}"})
    pay = db.scalar(select(WorkerPayment))
    owner.post(f"/worker-payments/{pay.id}/delete", {"reason": "Counted twice"})

    page = owner.get("/history").text
    assert page.index("Counted twice") < page.index("Reason 1")           # most recent first
    assert 'href="/history"' in owner.get("/").text and "Open the history" in owner.get("/settings").text
    only = owner.get("/history?kind=expenses").text
    assert "Reason 1" in only and "Counted twice" not in only
    found = owner.get("/history?q=counted").text
    assert "Counted twice" in found and "Reason 1" not in found
    assert "Nothing deleted matches that" in owner.get("/history?q=zzzz").text
    assert "%" not in [r["summary"] for r in deleting.history(db, text="%")]   # % means itself, not anything

    # It needs a login like every other page.
    for url in ("/history", "/project/1/delete", "/workers/1/delete", "/suppliers/1/delete", "/houses/1/delete"):
        response = anon.get(url, follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == "/login"
    assert owner.get("/project/99999/delete").status_code == 404


def test_upgrade_replaces_the_old_never_delete_rules(tmp_path):
    """A database from before deleting existed has rules that forbid it outright. The
    upgrade swaps them for the rules that allow a delete once the history records it."""
    engine = make_engine(tmp_path / "ridge.db")
    init_db(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP TRIGGER expenses_delete_needs_history")
        conn.exec_driver_sql(
            "CREATE TRIGGER expenses_no_delete BEFORE DELETE ON expenses BEGIN "
            "SELECT RAISE(ABORT, 'expenses are voided, never deleted'); END")
        conn.exec_driver_sql(
            "CREATE TRIGGER expense_edits_no_delete BEFORE DELETE ON expense_edits BEGIN "
            "SELECT RAISE(ABORT, 'change history is append-only'); END")
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA user_version = 5")
        conn.commit()
    init_db(engine)
    with engine.connect() as conn:
        names = {row[0] for row in conn.exec_driver_sql("SELECT name FROM sqlite_master WHERE type = 'trigger'")}
        columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(audit_log)")}
    engine.dispose()
    assert "expenses_no_delete" not in names and "expense_edits_no_delete" not in names
    assert set(TRIGGERS) <= names and {"summary", "reason", "part_of"} <= columns
