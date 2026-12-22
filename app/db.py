"""SQLite engine, pragmas, schema creation and the per-request session."""
from __future__ import annotations

import sqlite3
from datetime import timedelta
from pathlib import Path

from fastapi import Request
from sqlalchemy import create_engine, delete, event, func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from . import migrations
from .models import Base, Category, FormToken, Setting
from .util import utcnow

DEFAULT_CATEGORIES = [
    "Lumber",
    "Hardware",
    "Concrete",
    "Stain and paint",
    "Equipment rental",
    "Permits",
    "Disposal",
    "Fuel",
    "Tools",
    "Vehicle",
    "Insurance",
    "Other",
]

# Rules the database enforces itself, so a bug in the app cannot break them.
TRIGGERS = {
    "audit_log_no_update": (
        "BEFORE UPDATE ON audit_log BEGIN "
        "SELECT RAISE(ABORT, 'audit_log is append-only'); END"
    ),
    "audit_log_no_delete": (
        "BEFORE DELETE ON audit_log BEGIN "
        "SELECT RAISE(ABORT, 'audit_log is append-only'); END"
    ),
}


def _in_history(entity: str, id_column: str) -> str:
    """SQL that is true when the history holds a 'deleted' line for the row being removed."""
    return (
        "EXISTS (SELECT 1 FROM audit_log WHERE action = 'delete' "
        f"AND entity = '{entity}' AND entity_id = OLD.{id_column})"
    )


# An expense or a payment can be deleted, but only once the history holds a line saying
# what it was. The app always writes that line first (services/deleting.py); these rules
# stop anything else, a bug included, from removing a money entry without a trace.
for _table in ("expenses", "supplier_payments", "customer_payments", "worker_payments", "bank_entries"):
    TRIGGERS[f"{_table}_delete_needs_history"] = (
        f"BEFORE DELETE ON {_table} WHEN NOT {_in_history(_table, 'id')} BEGIN "
        "SELECT RAISE(ABORT, 'an entry can be deleted only after the history records it'); END"
    )
# The same for a day already confirmed as worked. A day that was only planned carries
# no pay and can simply be removed.
TRIGGERS["work_days_delete_needs_history"] = (
    f"BEFORE DELETE ON work_days WHEN OLD.status = 'worked' AND NOT {_in_history('work_days', 'id')} BEGIN "
    "SELECT RAISE(ABORT, 'a confirmed work day can be deleted only after the history records it'); END"
)

# An invoice changes no balance, but it is a document the business has sent out. It can
# be deleted, and like a money entry only once the history records what it was.
TRIGGERS["invoices_delete_needs_history"] = (
    f"BEFORE DELETE ON invoices WHEN NOT {_in_history('invoices', 'id')} BEGIN "
    "SELECT RAISE(ABORT, 'an invoice can be deleted only after the history records it'); END"
)

# The record of changes made to a saved payment or expense can be added to, never
# edited. It goes only together with the entry it belongs to, when that is deleted.
for _table, _parent, _link in (
    ("customer_payment_edits", "customer_payments", "payment_id"),
    ("worker_payment_edits", "worker_payments", "payment_id"),
    ("supplier_payment_edits", "supplier_payments", "payment_id"),
    ("bank_entry_edits", "bank_entries", "payment_id"),
    ("expense_edits", "expenses", "expense_id"),
):
    TRIGGERS[f"{_table}_no_update"] = (
        f"BEFORE UPDATE ON {_table} BEGIN "
        "SELECT RAISE(ABORT, 'change history is append-only'); END"
    )
    TRIGGERS[f"{_table}_delete_needs_history"] = (
        f"BEFORE DELETE ON {_table} WHEN NOT {_in_history(_parent, _link)} BEGIN "
        "SELECT RAISE(ABORT, 'change history goes only when its entry is deleted'); END"
    )


def make_engine(db_path: Path) -> Engine:
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 5},
    )

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_conn, _record):
        # Take transaction control away from the driver so BEGIN IMMEDIATE below is honoured.
        dbapi_conn.isolation_level = None
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA synchronous=FULL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.close()

    @event.listens_for(engine, "begin")
    def _on_begin(conn):
        # Take the write lock up front, for reads as well as writes. Requests then run one
        # at a time (each lasts milliseconds, and there is one user), and none can ever
        # fail halfway on a lock upgrade. A waiting request gets the busy timeout above.
        conn.exec_driver_sql("BEGIN IMMEDIATE")

    return engine


def _copy_before_upgrade(engine: Engine, first_step: int) -> None:
    """Keep a copy of the database as it was, beside it, before changing its tables."""
    source_path = Path(engine.url.database)
    target_path = source_path.with_name(f"{source_path.name}.before-step-{first_step}")
    if target_path.exists():
        return
    source = sqlite3.connect(source_path)
    target = sqlite3.connect(target_path)
    try:
        with target:
            source.backup(target)
    finally:
        source.close()
        target.close()


def init_db(engine: Engine) -> None:
    """Create tables and triggers, and seed the fixed starting data. Safe to run again.

    An existing database is first brought up to date step by step (see migrations.py);
    a new one is created directly from the models.
    """
    with engine.connect() as conn:
        is_new = migrations.is_new_database(conn)
        steps = [] if is_new else migrations.pending(conn)
    if steps:
        _copy_before_upgrade(engine, steps[0])
    with engine.begin() as conn:
        if is_new:
            Base.metadata.create_all(conn)
            migrations.stamp(conn)
        else:
            migrations.upgrade(conn)
            Base.metadata.create_all(conn)  # tables added since, which no step needs to build
    with engine.begin() as conn:
        for name, body in TRIGGERS.items():
            conn.exec_driver_sql(f"CREATE TRIGGER IF NOT EXISTS {name} {body}")
    with Session(engine) as db:
        if db.scalar(select(func.count()).select_from(Category)) == 0:
            db.add_all(Category(name=name) for name in DEFAULT_CATEGORIES)
        if db.get(Setting, "business_name") is None:
            db.add(Setting(key="business_name", value="Ridge"))
        from .services.quotes import seed_quote_templates  # here, not at the top: it imports this module

        seed_quote_templates(db)
        db.execute(delete(FormToken).where(FormToken.used_at < utcnow() - timedelta(days=2)))
        db.commit()


def get_db(request: Request):
    """One database session per request. Routes commit explicitly; anything else rolls back."""
    db: Session = request.app.state.SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_setting(db: Session, key: str, default: str = "") -> str:
    row = db.get(Setting, key)
    return row.value if row else default


def set_setting(db: Session, key: str, value: str) -> None:
    row = db.get(Setting, key)
    if row:
        row.value = value
    else:
        db.add(Setting(key=key, value=value))
