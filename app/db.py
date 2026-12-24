"""SQLite engine, pragmas, schema creation and the per-request session."""
from __future__ import annotations

import filecmp
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import Request
from sqlalchemy import create_engine, delete, event, func, select
from sqlalchemy import inspect as sa_inspect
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
    """SQL that is true when the history holds a 'deleted' line for the row being removed.

    The line has to be later than the last time an entry with this number was created.
    Numbers are not given out twice any more (see "A number is never given out twice"
    below), but before that rule a deleted entry's number could go to the next entry,
    and the line left by the first must not count for the second."""
    return (
        "EXISTS (SELECT 1 FROM audit_log AS gone WHERE gone.action = 'delete' "
        f"AND gone.entity = '{entity}' AND gone.entity_id = OLD.{id_column} "
        "AND gone.id > COALESCE((SELECT max(made.id) FROM audit_log AS made WHERE made.action = 'create' "
        f"AND made.entity = '{entity}' AND made.entity_id = OLD.{id_column}), 0))"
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

# A CHECK lets a row through when its answer is unknown, and "x IN (...)" is unknown
# for an empty x. Two rules in models.py have that gap: a move must say where the
# money went, and a fence project must say single or multiple. They are repeated here
# in a form that cannot be unknown. (The app has never saved either; this is so that
# nothing else can.)
for _when in ("INSERT", "UPDATE"):
    TRIGGERS[f"bank_entries_move_needs_destination_{_when.lower()}"] = (
        f"BEFORE {_when} ON bank_entries WHEN NEW.kind = 'move' AND NEW.to_account IS NULL BEGIN "
        "SELECT RAISE(ABORT, 'a move needs the account the money went to'); END"
    )
    TRIGGERS[f"projects_fence_needs_type_{_when.lower()}"] = (
        f"BEFORE {_when} ON projects WHEN NEW.section = 'fence' AND NEW.fence_type IS NULL BEGIN "
        "SELECT RAISE(ABORT, 'a fence project is single or multiple'); END"
    )


# ---------- a number is never given out twice ----------
#
# SQLite gives a new row the highest number in its table plus one. So when the newest
# row of a table is deleted, its number goes to the next row saved there, and a page
# still open somewhere else (the phone, another tab) then has Void, Delete and Change
# buttons that point at a different entry from the one it shows.
#
# So every row of these tables gets its number here instead: one more than the highest
# that table has EVER used. The history (audit_log) can only be added to, and it holds
# the number of everything that was deleted, so "ever used" is the larger of the highest
# number in the table now and the highest the history has for that table. Requests run
# one at a time (see _on_begin below), so two saves can never pick the same number.
#
# Not done with SQLite's AUTOINCREMENT, because that cannot be added to a table that
# exists: every money table would have to be rebuilt.
NUMBERED = frozenset({
    "projects", "houses", "categories", "suppliers", "expenses", "supplier_payments", "customer_payments",
    "workers", "work_days", "worker_payments", "bank_entries", "quote_categories", "quote_template_items",
    "quotes", "invoices",
})


def highest_number_used(session: Session, table: str) -> int:
    """The highest number a row of `table` has ever had, deleted rows included."""
    conn = session.connection()
    in_table = conn.exec_driver_sql(f'SELECT max(id) FROM "{table}"').scalar() or 0
    in_history = conn.exec_driver_sql(
        "SELECT max(entity_id) FROM audit_log WHERE entity = ?", (table,)
    ).scalar() or 0
    return max(int(in_table), int(in_history))


@event.listens_for(Session, "before_flush")
def _number_new_rows(session: Session, _flush_context, _instances) -> None:
    new = [obj for obj in session.new if getattr(obj, "__tablename__", "") in NUMBERED]
    waiting = [obj for obj in new if obj.id is None]
    if not waiting:
        return
    # In the order they were added, so rows saved together are numbered as they were written.
    waiting.sort(key=lambda obj: sa_inspect(obj).insert_order)
    highest: dict[str, int] = {}
    for obj in waiting:
        table = obj.__tablename__
        if table not in highest:
            # A row being saved alongside with a number given by hand counts as used as well.
            given = [other.id for other in new if other.__tablename__ == table and other.id is not None]
            highest[table] = max([highest_number_used(session, table), *given])
        highest[table] += 1
        obj.id = highest[table]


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


def _copy_before_upgrade(engine: Engine, first_step: int) -> Path:
    """Keep a copy of the database as it was, beside it, before changing its tables.

    Returns the file that holds the copy. Normally that is ridge.db.before-step-N. When
    a file of that name is already there and holds a DIFFERENT database (an older backup
    was put back and is now being upgraded in its turn), the copy is kept under the same
    name with the time added, and the earlier one is left alone. A start that is tried
    again and again on the same database makes one copy, not one per try.
    """
    source_path = Path(engine.url.database)
    target_path = source_path.with_name(f"{source_path.name}.before-step-{first_step}")
    fresh = target_path.with_name(f"{target_path.name}.new")
    fresh.unlink(missing_ok=True)
    source = sqlite3.connect(source_path)
    target = sqlite3.connect(fresh)
    try:
        with target:
            source.backup(target)
    finally:
        source.close()
        target.close()
    if not target_path.exists():
        fresh.replace(target_path)
        return target_path
    for kept in sorted(target_path.parent.iterdir()):
        named_for_this_step = kept.name == target_path.name or kept.name.startswith(f"{target_path.name}.")
        if named_for_this_step and kept != fresh and kept.is_file() and filecmp.cmp(kept, fresh, shallow=False):
            fresh.unlink()
            return kept  # this very database is already copied
    stamp = f"{datetime.now():%Y%m%d-%H%M%S}"
    stamped = target_path.with_name(f"{target_path.name}.{stamp}")
    count = 1
    while stamped.exists():  # never write over a copy that is already there
        count += 1
        stamped = target_path.with_name(f"{target_path.name}.{stamp}-{count}")
    fresh.replace(stamped)
    return stamped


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
        existing = dict(conn.exec_driver_sql("SELECT name, sql FROM sqlite_master WHERE type = 'trigger'").all())
        for name, body in TRIGGERS.items():
            wanted = f"CREATE TRIGGER {name} {body}"
            have = existing.get(name)
            if have is not None and " ".join(have.split()) != " ".join(wanted.split()):
                # The rule was reworded in a newer version of the app: put the new wording in.
                conn.exec_driver_sql(f"DROP TRIGGER {name}")
                have = None
            if have is None:
                conn.exec_driver_sql(wanted)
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
