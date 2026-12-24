"""Schema changes for databases that already hold data.

A brand-new database is created straight from the models. An existing one is brought
up to date by running, in order, every numbered step it has not had yet. The number
it has reached is kept in the database file itself (SQLite's user_version).

Rules for adding a step:
  * give it the next number and never edit or reorder an earlier one;
  * only touch tables that already exist (new tables are created from the models);
  * make the model match what the step produces.
"""
from __future__ import annotations

import re

from sqlalchemy.engine import Connection

from . import methods

# The tables whose `method` column the database itself restricts to a list of values.
METHOD_TABLES = ("expenses", "supplier_payments", "customer_payments", "worker_payments")
# A rule that limits what `method` may hold, however it is spaced or cased.
_LIMITS_METHOD = re.compile(r"\bmethod\s+(?:NOT\s+)?IN\s*\(|\bmethod\s*(?:=|<>|!=)", re.IGNORECASE)


def widen_methods(conn: Connection) -> None:
    """Let the four money tables accept the newer ways of paying.

    Each of these tables was created with a rule naming the only values `method` may
    hold. SQLite has no command to change such a rule, and rebuilding four tables full
    of money entries to change one line is more risk than the change deserves. This is
    the procedure SQLite documents for exactly this case ("Making Other Kinds Of Table
    Schema Changes", for changes that do not alter what is stored): the rule's text is
    replaced where the database keeps it. No row is read or written, and every row that
    was valid stays valid, because the new list only adds to the old one.

    It is checked before and after. Before anything is changed: a table that limits
    `method` in a wording this step does not know stops the upgrade. Afterwards: every
    table that had the old list now has the new one, and SQLite's own integrity check
    passes (it re-tests every row against the rules). And it runs inside the upgrade's
    transaction, so any failure leaves the database exactly as it was.
    """
    rows = conn.exec_driver_sql(
        "SELECT name, sql FROM sqlite_master WHERE type = 'table' AND name IN (%s)"
        % ",".join("?" * len(METHOD_TABLES)),
        METHOD_TABLES,
    ).all()
    # Every one of these tables that limits `method` at all carries either the old list or
    # the new one: no version of the app has written the rule any other way. One that
    # limits it in some other wording is not a table this step understands, so it stops
    # here, before anything is changed, rather than pass it over and let the first payment
    # by a newer way be refused later. (A table with no rule on `method` accepts every way
    # already, and needs nothing.)
    unknown = [
        name for name, sql in rows
        if _LIMITS_METHOD.search(sql) and methods.OLD_LIST not in sql and methods.NEW_LIST not in sql
    ]
    if unknown:
        raise RuntimeError(
            "The rule on how a payment may be marked is not one this upgrade knows, on: "
            + ", ".join(sorted(unknown)) + ". Nothing was changed."
        )
    todo = [(name, sql) for name, sql in rows if methods.OLD_LIST in sql]
    if not todo:
        return  # every table already has the new list
    version = conn.exec_driver_sql("PRAGMA schema_version").scalar()
    conn.exec_driver_sql("PRAGMA writable_schema = ON")
    try:
        for name, sql in todo:
            conn.exec_driver_sql(
                "UPDATE sqlite_master SET sql = ? WHERE type = 'table' AND name = ?",
                (sql.replace(methods.OLD_LIST, methods.NEW_LIST), name),
            )
        # Tells this connection, and every other, to read the table definitions again.
        conn.exec_driver_sql(f"PRAGMA schema_version = {int(version) + 1}")
    finally:
        conn.exec_driver_sql("PRAGMA writable_schema = OFF")

    after = dict(
        conn.exec_driver_sql(
            "SELECT name, sql FROM sqlite_master WHERE type = 'table' AND name IN (%s)"
            % ",".join("?" * len(METHOD_TABLES)),
            METHOD_TABLES,
        ).all()
    )
    for name, _sql in todo:
        if methods.NEW_LIST not in after[name] or methods.OLD_LIST in after[name]:
            raise RuntimeError(f"The payment methods of table {name} were not updated.")
    problems = [row[0] for row in conn.exec_driver_sql("PRAGMA integrity_check")]
    if problems != ["ok"]:
        raise RuntimeError("The database failed its integrity check after the upgrade: " + "; ".join(problems[:5]))


def index_history(conn: Connection) -> None:
    """The history is looked up by entry each time one is created or deleted (db.py):
    give it an index for that. A database that has no history table yet is left alone,
    like a missing column: the table is about to be created from the models, index included."""
    if conn.exec_driver_sql("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'audit_log'").first():
        conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_audit_log_entity ON audit_log (entity, entity_id)")


# A step is a list of SQL statements, of (table, column, definition) to add a column,
# or of functions that are given the connection.
STEPS: dict[int, list] = {
    # 1 is the first schema, before any numbered step existed.
    2: [  # each house gets its own customer and price; client payments can belong to a house
        "ALTER TABLE houses ADD COLUMN customer_name TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE houses ADD COLUMN customer_phone TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE houses ADD COLUMN price_cents INTEGER CHECK (price_cents IS NULL OR price_cents >= 0)",
        "ALTER TABLE customer_payments ADD COLUMN house_id INTEGER REFERENCES houses(id)",
        "CREATE INDEX IF NOT EXISTS ix_customer_payments_house ON customer_payments (house_id)",
    ],
    3: [  # quote settings first filled in from a sample quote: drop what came from that sample
        # The usual comments said both "valid for 30 days" and "valid for seven days".
        "UPDATE settings SET value = replace(value,"
        " '4. Quote valid for seven days and any changes are subject to additional fees.',"
        " '4. Any changes are subject to additional fees.') WHERE key = 'quote_comments'",
        # The next quote number was started from the sample's number. Empty means the
        # owner types the number on each quote.
        "UPDATE settings SET value = '' WHERE key = 'quote_next_number' AND value IN ('68029', '68030')",
    ],
    4: [  # quotes gain a customer name, a choice of layout, and optional HST
        ("quotes", "customer_name", "TEXT NOT NULL DEFAULT ''"),
        ("quotes", "layout", "TEXT NOT NULL DEFAULT 'sections' CHECK (layout IN ('sections','simple'))"),
        ("quotes", "tax_rate_bp", "INTEGER CHECK (tax_rate_bp IS NULL OR (tax_rate_bp >= 0 AND tax_rate_bp <= 10000))"),
    ],
    5: [  # each quote category can carry its own comments
        ("quote_categories", "comments", "TEXT NOT NULL DEFAULT ''"),
    ],
    6: [  # entries can be deleted, and the history says what each deleted entry was
        ("audit_log", "summary", "TEXT NOT NULL DEFAULT ''"),
        ("audit_log", "reason", "TEXT NOT NULL DEFAULT ''"),
        ("audit_log", "part_of", "TEXT NOT NULL DEFAULT ''"),
        # The rules that forbade deleting outright. db.py puts back rules that allow a
        # delete once the history holds a line about it.
        "DROP TRIGGER IF EXISTS expenses_no_delete",
        "DROP TRIGGER IF EXISTS supplier_payments_no_delete",
        "DROP TRIGGER IF EXISTS customer_payments_no_delete",
        "DROP TRIGGER IF EXISTS worker_payments_no_delete",
        "DROP TRIGGER IF EXISTS work_days_no_delete_worked",
        "DROP TRIGGER IF EXISTS customer_payment_edits_no_delete",
        "DROP TRIGGER IF EXISTS worker_payment_edits_no_delete",
        "DROP TRIGGER IF EXISTS supplier_payment_edits_no_delete",
        "DROP TRIGGER IF EXISTS expense_edits_no_delete",
    ],
    7: [  # payments can be marked direct deposit, debit card, credit card or other digital
        widen_methods,
    ],
    8: [
        # A change to an expense's date or way of paying is kept with its reason, like a
        # change of amount: the record of changes gains the old and new of each.
        ("expense_edits", "old_date", "TEXT"),
        ("expense_edits", "new_date", "TEXT"),
        ("expense_edits", "old_method", "TEXT"),
        ("expense_edits", "new_method", "TEXT"),
        ("expense_edits", "old_pay_status", "TEXT"),
        ("expense_edits", "new_pay_status", "TEXT"),
        index_history,
    ],
}
LATEST = max(STEPS)


def _add_column(conn: Connection, table: str, column: str, definition: str) -> None:
    """Add a column to a table that already exists and lacks it. A table that is not
    there yet is left alone: it is about to be created from the models, column included."""
    existing = [row[1] for row in conn.exec_driver_sql(f"PRAGMA table_info({table})")]
    if existing and column not in existing:
        conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def is_new_database(conn: Connection) -> bool:
    row = conn.exec_driver_sql(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'projects'"
    ).first()
    return row is None


def pending(conn: Connection) -> list[int]:
    """The numbered steps an existing database has not had yet."""
    reached = max(conn.exec_driver_sql("PRAGMA user_version").scalar() or 0, 1)
    return [number for number in sorted(STEPS) if number > reached]


def upgrade(conn: Connection) -> list[int]:
    """Run the steps an existing database is missing. Returns the numbers that ran."""
    steps = pending(conn)
    for number in steps:
        for statement in STEPS[number]:
            if isinstance(statement, tuple):  # (table, column, definition): add a column
                _add_column(conn, *statement)
            elif callable(statement):
                statement(conn)
            else:
                conn.exec_driver_sql(statement)
    stamp(conn)
    return steps


def stamp(conn: Connection) -> None:
    conn.exec_driver_sql(f"PRAGMA user_version = {LATEST}")
