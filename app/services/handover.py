"""Clearing out what was entered while testing, before the system is handed over.

What is kept is how the system is SET UP: the business name, the expense categories,
everything under Settings > Quotes and invoices (company details, usual comments,
categories, their items and comments, the HST/GST number and the usual invoice note)
and the uploaded logo. What goes is everything that was ENTERED: projects, houses,
expenses, the labour schedule, workers, suppliers, every payment, quotes, invoices, the
record of changes, the login and its sessions, and the backup password, so the new
owner chooses their own.

It is done by building a new, empty database and carrying the set-up across, rather
than by deleting rows: the database itself refuses to delete an expense or a payment,
and a new one also starts every list from number 1 again. The old database is moved
into a folder beside it, complete, so nothing is lost if this was run by mistake.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

from ..db import init_db, make_engine

# Carried across, in an order that satisfies the links between them.
KEPT_TABLES = ("settings", "categories", "quote_categories", "quote_template_items")
# Settings that belong to whoever used the system before, not to how it is set up.
PERSONAL_SETTINGS = ("backup_password", "backup_last_download")
# What the summary counts, to show what is about to go.
ENTERED_TABLES = (
    "projects", "expenses", "work_days", "workers", "suppliers",
    "customer_payments", "worker_payments", "supplier_payments", "bank_entries", "quotes", "invoices",
)


def _count(con: sqlite3.Connection, schema: str, table: str) -> int:
    try:
        return con.execute(f'SELECT count(*) FROM {schema}."{table}"').fetchone()[0]
    except sqlite3.OperationalError:  # a table this database does not have yet
        return 0


def entry_counts(data_dir: Path) -> dict[str, int]:
    """How many of each kind of entry the live database holds."""
    con = sqlite3.connect(data_dir / "ridge.db")
    try:
        return {table: _count(con, "main", table) for table in ENTERED_TABLES}
    finally:
        con.close()


def clear_entries(data_dir: Path) -> dict:
    """Replace the live database with an empty one that keeps the set-up.

    The app must not be running. Returns what was cleared, what was kept, and the
    folder the old database was moved to.
    """
    live = data_dir / "ridge.db"
    if not live.exists():
        raise FileNotFoundError(f"There is no database at {live}")
    fresh = data_dir / "ridge.db.fresh"
    for suffix in ("", "-wal", "-shm"):
        Path(f"{fresh}{suffix}").unlink(missing_ok=True)

    # A new database exactly as a first start makes it: tables, rules and starting values.
    engine = make_engine(fresh)
    try:
        init_db(engine)
    finally:
        engine.dispose()

    con = sqlite3.connect(fresh, isolation_level=None)
    try:
        con.execute("ATTACH DATABASE ? AS old", (str(live),))
        cleared = {table: _count(con, "old", table) for table in ENTERED_TABLES}
        con.execute("BEGIN")
        for table in reversed(KEPT_TABLES):
            con.execute(f'DELETE FROM main."{table}"')
        kept = {}
        for table in KEPT_TABLES:
            # Only the columns both have, by name: a database that was upgraded step by
            # step keeps its columns in a different order from a newly made one.
            old_columns = {row[1] for row in con.execute(f'PRAGMA old.table_info("{table}")')}
            columns = [row[1] for row in con.execute(f'PRAGMA main.table_info("{table}")') if row[1] in old_columns]
            if not columns:
                continue
            names = ", ".join(f'"{column}"' for column in columns)
            sql = f'INSERT INTO main."{table}" ({names}) SELECT {names} FROM old."{table}"'
            if table == "settings":
                marks = ", ".join("?" for _ in PERSONAL_SETTINGS)
                con.execute(f"{sql} WHERE key NOT IN ({marks})", PERSONAL_SETTINGS)
            else:
                con.execute(sql)
            kept[table] = _count(con, "main", table)
        con.execute("COMMIT")
        con.execute("DETACH DATABASE old")
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        verdict = con.execute("PRAGMA integrity_check").fetchone()[0]
    except Exception:
        con.close()
        for suffix in ("", "-wal", "-shm"):
            Path(f"{fresh}{suffix}").unlink(missing_ok=True)
        raise
    con.close()
    if verdict != "ok":
        for suffix in ("", "-wal", "-shm"):
            Path(f"{fresh}{suffix}").unlink(missing_ok=True)
        raise RuntimeError(f"The new database failed its check ({verdict}). Nothing was changed.")

    # Fold the old database's side files into it, then move it away whole.
    old = sqlite3.connect(live)
    try:
        old.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        old.close()
    aside = data_dir / f"before-clear-{datetime.now():%Y%m%d-%H%M%S}"
    aside.mkdir()
    for suffix in ("", "-wal", "-shm"):
        part = Path(f"{live}{suffix}")
        if part.exists():
            part.replace(aside / part.name)
    for suffix in ("", "-wal", "-shm"):
        part = Path(f"{fresh}{suffix}")
        if part.exists():
            part.replace(Path(f"{live}{suffix}"))

    return {
        "cleared": cleared,
        "kept": kept,
        "logo_kept": (data_dir / "uploads" / "quote-logo.png").is_file(),
        "aside": aside,
    }
