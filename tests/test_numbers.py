"""A number is never given out twice, and the database's own rules mean what they say.

SQLite hands the number of the newest row to the next one once that row is deleted. A
page still open on another device would then have Void, Delete and Change buttons that
point at a different entry from the one it shows. So the app numbers its own rows: one
more than the highest number the table has ever used, deleted rows included."""
from __future__ import annotations

import sqlite3
from datetime import date, timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import db as database
from app import methods, migrations
from app.db import NUMBERED, TRIGGERS, init_db, make_engine
from app.models import (
    AuditLog,
    BankEntry,
    Category,
    CustomerPayment,
    Expense,
    ExpenseEdit,
    House,
    Invoice,
    Project,
    Quote,
    QuoteCategory,
    QuoteTemplateItem,
    Supplier,
    SupplierPayment,
    WorkDay,
    Worker,
    WorkerPayment,
)
from app.services import deleting
from app.services.audit import audit
from app.util import today

TODAY = today("America/Toronto")
PAST = TODAY - timedelta(days=1)


def newest(db, model):
    db.expire_all()
    return db.scalar(select(model).order_by(model.id.desc()))


def setup(owner, db) -> tuple[Project, Worker, Supplier]:
    owner.post("/projects/other/new", {"project_name": "Cedar deck", "price": "9000", "customer_name": "Jordan Avery"})
    owner.post("/workers", {"name": "Sam Ortiz", "day_rate": "200"})
    owner.post("/suppliers", {"name": "Northside Lumber"})
    return db.scalar(select(Project)), db.scalar(select(Worker)), db.scalar(select(Supplier))


def test_a_deleted_entrys_number_is_not_given_to_the_next_one(owner, db):
    """Through the real forms, for every kind of money entry: save one, delete it, save
    another. The second gets a new number, so a Void, Change or Delete still on screen
    for the first one answers Not found and the second is untouched."""
    project, worker, supplier = setup(owner, db)
    pay = {"date": TODAY.isoformat(), "amount": "300", "method": "cash"}
    kinds = [
        (BankEntry, "/bank-entries", lambda: owner.post("/banking/cash/entries", {"kind": "in", "date": TODAY.isoformat(), "amount": "500", "reason": "owner"})),
        (WorkerPayment, "/worker-payments", lambda: owner.post(f"/workers/{worker.id}/payments", pay)),
        (SupplierPayment, "/supplier-payments", lambda: owner.post(f"/suppliers/{supplier.id}/payments", pay)),
        (CustomerPayment, "/customer-payments", lambda: owner.post(f"/project/{project.id}/payments", pay)),
        (Expense, "/expenses", lambda: owner.post("/expenses", {**pay, "category_id": "1", "confirm_duplicate": "1"})),
    ]
    for model, prefix, save in kinds:
        save()
        first = newest(db, model).id
        owner.post(f"{prefix}/{first}/delete", {"reason": "Entered by mistake"})
        assert newest(db, model) is None, model.__tablename__
        save()
        second = newest(db, model)
        assert second.id == first + 1, model.__tablename__

        # What a page loaded before the delete would still send for the first entry.
        change = f"{prefix}/{first}/edit" if model is not Expense else f"{prefix}/{first}"
        for url, form in (
            (f"{prefix}/{first}/void", {"reason": "This one was a mistake"}),
            (f"{prefix}/{first}/delete", {"reason": "This one was a mistake"}),
            (change, {**pay, "amount": "1", "category_id": "1", "reason": "Wrong amount"}),
        ):
            assert owner.post(url, form).status_code == 404, url
        still = newest(db, model)
        assert (still.id, still.voided_at, still.amount_cents) == (second.id, None, second.amount_cents), model.__tablename__

    # The same for the things entries are filed under: a new project never takes over the
    # number of a deleted one, so nothing left open for the old one can reach the new one.
    owner.post("/projects/other/new", {"project_name": "Shed"})
    shed = newest(db, Project).id
    owner.post(f"/project/{shed}/delete", {"confirm_name": "Shed", "reason": "Cancelled"})
    owner.post("/projects/other/new", {"project_name": "Pergola"})
    pergola = newest(db, Project)
    assert pergola.id == shed + 1
    assert owner.post(f"/project/{shed}/payments", pay).status_code == 404
    assert db.scalar(select(CustomerPayment).where(CustomerPayment.project_id == pergola.id)) is None


def test_every_numbered_table_takes_its_numbers_from_the_history_too(db):
    """Numbers come from the larger of what is in the table and what the history says was
    once there. Here the history says each table once reached 40, and holds nothing."""
    for table in sorted(NUMBERED):
        db.add(AuditLog(action="delete", entity=table, entity_id=40, summary="Something that was deleted"))
    db.commit()

    project = Project(section="other", name="Deck")
    worker = Worker(name="Sam Ortiz", day_rate_cents=20000)
    supplier = Supplier(name="Northside Lumber")
    quote_category = QuoteCategory(name="Gazebo", kind="items")
    db.add_all([project, worker, supplier, quote_category])
    db.flush()
    made = [
        project, worker, supplier, quote_category,
        House(project_id=project.id, house_number="12"),
        Category(name="Skips"),
        Expense(date=PAST, category_id=1, amount_cents=100, pay_status="paid", method="cash"),
        SupplierPayment(supplier_id=supplier.id, date=PAST, amount_cents=100, method="cash"),
        CustomerPayment(project_id=project.id, date=PAST, amount_cents=100, method="cash"),
        WorkDay(worker_id=worker.id, date=PAST, status="planned", half_days=2),
        WorkerPayment(worker_id=worker.id, date=PAST, amount_cents=100, method="cash"),
        BankEntry(date=PAST, kind="in", account="cash", amount_cents=100, reason="owner"),
        QuoteTemplateItem(category_id=quote_category.id, description="Posts"),
        Quote(number="900", date=PAST, address="12 Example Street"),
        Invoice(number="900", date=PAST, address="12 Example Street"),
    ]
    db.add_all(made[4:])
    db.commit()
    assert {row.__tablename__ for row in made} == set(NUMBERED)       # every numbered table is tried here
    seeded = {"categories", "quote_categories", "quote_template_items"}  # these start with rows of their own
    for row in made:
        expected = 41 if row.__tablename__ not in seeded else None
        assert row.id > 40 and (expected is None or row.id == expected), (row.__tablename__, row.id)

    # Rows saved together are numbered in the order they were added.
    grove = Project(section="fence", fence_type="multiple", name="Maple Grove")
    grove.houses = [House(house_number=number) for number in ("101", "103", "105")]
    db.add(grove)
    db.commit()
    assert [(h.house_number, h.id) for h in grove.houses] == [("101", 42), ("103", 43), ("105", 44)]
    # A number that was given by hand is left alone.
    db.add(Supplier(id=500, name="Ready Concrete"))
    db.add(Supplier(name="Hardware Depot"))
    db.commit()
    assert db.scalar(select(Supplier.id).where(Supplier.name == "Hardware Depot")) == 501


def test_the_delete_rule_wants_a_history_line_of_the_entrys_own(owner, db):
    """The database lets a money entry go only once the history records it. A line left by
    an earlier entry that had the same number does not count: before numbers stopped
    being given out twice, that could happen, and such entries may still exist."""
    setup(owner, db)
    owner.post("/banking/cash/entries", {"kind": "in", "date": TODAY.isoformat(), "amount": "500", "reason": "owner"})
    first = newest(db, BankEntry).id
    owner.post(f"/bank-entries/{first}/delete", {"reason": "Entered by mistake"})
    assert db.scalar(select(AuditLog.id).where(AuditLog.action == "delete", AuditLog.entity == "bank_entries")) is not None

    # An entry that took over the first one's number, as could happen before.
    again = BankEntry(id=first, date=TODAY, kind="out", account="cash", amount_cents=7500, reason="other")
    db.add(again)
    audit(db, None, "create", again)
    db.add(banking_edit(again))
    db.commit()
    for statement in ("DELETE FROM bank_entry_edits", "DELETE FROM bank_entries"):
        with pytest.raises(IntegrityError):
            db.execute(text(statement))
        db.rollback()
    assert db.get(BankEntry, first).amount_cents == 7500

    # The app's own delete writes the line first, so it goes through, and says what went.
    deleting.delete_entry(db, None, db.get(BankEntry, first), "Not business money")
    db.commit()
    assert db.get(BankEntry, first) is None
    lines = db.scalars(select(AuditLog).where(AuditLog.action == "delete", AuditLog.entity == "bank_entries").order_by(AuditLog.id)).all()
    assert len(lines) == 2 and "Withdrawal of $75.00 from Cash" in lines[1].summary

    # The same holds on the older money tables.
    owner.post("/expenses", {"date": TODAY.isoformat(), "category_id": "1", "amount": "40", "method": "cash"})
    with pytest.raises(IntegrityError):
        db.execute(text("DELETE FROM expenses"))
    db.rollback()


def banking_edit(entry: BankEntry):
    from app.models import BankEntryEdit

    return BankEntryEdit(
        payment_id=entry.id, old_amount_cents=entry.amount_cents, new_amount_cents=entry.amount_cents,
        old_date=entry.date, new_date=entry.date, old_method=None, new_method=None, note="Looked at again",
    )


def test_rules_reworded_in_a_newer_version_replace_the_old_wording(tmp_path):
    """The database's own rules are put in when it is opened. One whose wording has
    changed since the database was made is replaced, not left as it was."""
    path = tmp_path / "ridge.db"
    engine = make_engine(path)
    init_db(engine)
    engine.dispose()

    def rules() -> dict[str, str]:
        con = sqlite3.connect(path)
        try:
            return dict(con.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger'"))
        finally:
            con.close()

    wanted = rules()
    assert set(wanted) == set(TRIGGERS)
    # Put one back to how every database has it that was made before this version.
    old_body = (
        "BEFORE DELETE ON expenses WHEN NOT EXISTS (SELECT 1 FROM audit_log WHERE action = 'delete' "
        "AND entity = 'expenses' AND entity_id = OLD.id) BEGIN "
        "SELECT RAISE(ABORT, 'an entry can be deleted only after the history records it'); END"
    )
    con = sqlite3.connect(path)
    con.execute("DROP TRIGGER expenses_delete_needs_history")
    con.execute(f"CREATE TRIGGER expenses_delete_needs_history {old_body}")
    con.execute("DROP TRIGGER bank_entries_move_needs_destination_insert")     # and one it never had
    con.commit()
    con.close()
    assert rules() != wanted

    engine = make_engine(path)
    init_db(engine)
    init_db(engine)  # a second start changes nothing
    engine.dispose()
    assert rules() == wanted


def test_the_database_refuses_what_a_check_alone_lets_through(db):
    """A CHECK passes when its answer is unknown. A move with no destination, and a fence
    project that is neither single nor multiple, are refused by rules of their own."""
    db.add(BankEntry(date=PAST, kind="move", account="cash", to_account="digital", amount_cents=100))
    db.add(Project(section="fence", fence_type="single", name="14 Birch Lane"))
    db.commit()
    for statement in (
        "INSERT INTO bank_entries (id, date, kind, account, to_account, amount_cents, reason, note, created_at) "
        "VALUES (99, '2026-12-01', 'move', 'cash', NULL, 100, '', '', '2026-12-01T00:00:00Z')",
        "UPDATE bank_entries SET to_account = NULL",
        "INSERT INTO projects (id, section, fence_type, name, customer_name, customer_phone, status, note, created_at) "
        "VALUES (99, 'fence', NULL, 'No type', '', '', 'active', '', '2026-12-01T00:00:00Z')",
        "UPDATE projects SET fence_type = NULL",
    ):
        with pytest.raises(IntegrityError):
            db.execute(text(statement))
        db.rollback()
    # What was always allowed still is.
    db.execute(text("UPDATE bank_entries SET note = 'Taken to the bank'"))
    db.execute(text("UPDATE projects SET note = 'Rear lot line'"))
    db.commit()


def test_upgrade_adds_what_an_expense_change_now_records(tmp_path):
    """Step 8 on a database made before it: the record of an expense's changes gains the
    date and the way of paying, the history gains its index, every row is as it was, and
    a copy is kept first."""
    path = tmp_path / "ridge.db"
    engine = make_engine(path)
    init_db(engine)
    with Session(engine) as session:
        session.add(Expense(date=date(2026, 1, 6), category_id=1, amount_cents=5000, pay_status="paid", method="cash"))
        session.flush()
        session.add(ExpenseEdit(expense_id=1, old_amount_cents=4000, new_amount_cents=5000, note="Receipt said 50"))
        session.commit()
    engine.dispose()

    # Put the file back to how it was at step 7.
    old = sqlite3.connect(path)
    for column in ("old_date", "new_date", "old_method", "new_method", "old_pay_status", "new_pay_status"):
        old.execute(f"ALTER TABLE expense_edits DROP COLUMN {column}")
    old.execute("DROP INDEX ix_audit_log_entity")
    old.execute("PRAGMA user_version = 7")
    old.commit()
    old.close()

    engine = make_engine(path)
    init_db(engine)
    init_db(engine)
    with Session(engine) as session:
        assert session.execute(text("PRAGMA user_version")).scalar() == migrations.LATEST == 8
        columns = [row[1] for row in session.execute(text("PRAGMA table_info(expense_edits)"))]
        assert columns[-6:] == ["old_date", "new_date", "old_method", "new_method", "old_pay_status", "new_pay_status"]
        assert session.execute(text("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'ix_audit_log_entity'")).scalar() == 1
        kept = session.scalar(select(ExpenseEdit))
        assert (kept.old_amount_cents, kept.new_amount_cents, kept.note, kept.new_date, kept.new_method) == (4000, 5000, "Receipt said 50", None, None)
        assert [row[0] for row in session.execute(text("PRAGMA integrity_check"))] == ["ok"]
    engine.dispose()
    assert (tmp_path / "ridge.db.before-step-8").exists()


def test_the_copy_before_an_upgrade_is_of_the_database_being_upgraded(tmp_path):
    """The copy kept before an upgrade is not skipped because a file of that name is
    there: a different database (an older backup put back) gets a copy of its own, and
    the same database tried again does not get a second one."""
    path = tmp_path / "ridge.db"
    engine = make_engine(path)
    init_db(engine)
    with Session(engine) as session:
        session.add(Worker(name="Sam Ortiz", day_rate_cents=20000))
        session.commit()

    def copies() -> list[str]:
        return sorted(p.name for p in tmp_path.glob("ridge.db.before-step-*"))

    first = database._copy_before_upgrade(engine, 9)
    assert first.name == "ridge.db.before-step-9" and copies() == ["ridge.db.before-step-9"]
    # Tried again on the same database (a start that failed and was repeated): no second copy.
    assert database._copy_before_upgrade(engine, 9) == first and copies() == ["ridge.db.before-step-9"]

    # A different database in its place: it is copied too, and the first copy is left alone.
    with Session(engine) as session:
        session.add(Worker(name="Devon Clarke", day_rate_cents=22000))
        session.commit()
    second = database._copy_before_upgrade(engine, 9)
    assert second.name.startswith("ridge.db.before-step-9.") and len(copies()) == 2
    assert database._copy_before_upgrade(engine, 9) == second and len(copies()) == 2
    engine.dispose()

    def workers(file) -> int:
        con = sqlite3.connect(file)
        try:
            return con.execute("SELECT count(*) FROM workers").fetchone()[0]
        finally:
            con.close()

    assert (workers(first), workers(second)) == (1, 2)


def test_an_upgrade_stops_at_a_rule_it_does_not_know(tmp_path):
    """Step 7 widens the rule on how a payment may be marked. A table that limits it in a
    wording no version of the app wrote is not passed over: the upgrade stops before
    anything is changed. A table with no such rule needs nothing and is left alone."""
    path = tmp_path / "ridge.db"
    engine = make_engine(path)
    init_db(engine)
    engine.dispose()

    spaced = "method IN ('cash', 'etransfer', 'cheque', 'card')"
    old = sqlite3.connect(path)
    old.execute("PRAGMA writable_schema = ON")
    for table in migrations.METHOD_TABLES:
        sql = old.execute("SELECT sql FROM sqlite_master WHERE name = ?", (table,)).fetchone()[0]
        new = sql.replace(methods.NEW_LIST, spaced if table == "worker_payments" else methods.OLD_LIST)
        old.execute("UPDATE sqlite_master SET sql = ? WHERE name = ?", (new, table))
    old.execute("PRAGMA writable_schema = OFF")
    old.execute("PRAGMA user_version = 6")
    old.commit()
    old.close()

    engine = make_engine(path)
    with pytest.raises(RuntimeError, match="worker_payments"):
        init_db(engine)
    engine.dispose()
    check = sqlite3.connect(path)
    assert check.execute("PRAGMA user_version").fetchone()[0] == 6            # nothing was changed
    assert methods.OLD_LIST in check.execute("SELECT sql FROM sqlite_master WHERE name = 'expenses'").fetchone()[0]
    check.close()
