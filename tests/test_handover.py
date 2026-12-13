"""Clearing the test entries before handover: the set-up stays, everything entered goes."""
from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.application import create_app
from app.cli import seed_demo_data
from app.db import TRIGGERS, get_setting
from app.models import (
    AuditLog,
    Category,
    Expense,
    Project,
    Quote,
    QuoteCategory,
    QuoteTemplateItem,
    SessionRow,
    User,
    Worker,
)
from app.services import backup, handover
from app.services import quotes as quote_svc
from app.util import today

from .conftest import TEST_HASH, TEST_PASSWORD, log_in
from .test_quotes import FENCE, quote_form


def count(db, model) -> int:
    return db.scalar(select(func.count()).select_from(model))


def test_clearing_keeps_the_setup_and_removes_what_was_entered(owner, db, app):
    settings = app.state.settings
    data_dir = settings.data_dir

    # While testing: sample projects and crew, a quote, and the owner's own set-up.
    seed_demo_data(db, today("America/Toronto"))
    db.commit()
    owner.post("/settings/business", {"business_name": "Rock Ridge Builders"})
    owner.post("/settings/categories", {"name": "Dump fees"})
    owner.post("/settings/quotes/business", {
        "quote_company": "ROCKRIDGE BUILDERS LTD.", "quote_tagline": "FENCES AND DECKS",
        "quote_contact": "(555) 010-0000", "quote_thanks": "THANK YOU", "quote_total_note": "* Plus HST",
        "quote_next_number": "", "quote_tax_rate": "13",
    })
    owner.post("/settings/quotes/categories", {"name": "Gazebo", "kind": "items"})
    gazebo = db.scalar(select(QuoteCategory).where(QuoteCategory.name == "Gazebo"))
    owner.post(f"/settings/quotes/categories/{gazebo.id}/items", {"description": "Cedar posts"})
    owner.post(f"/settings/quotes/categories/{gazebo.id}/comments", {"comments": "1. Cedar is stained on site."})
    owner.post("/quotes", quote_form(db, FENCE, number="5465"))
    owner.post("/settings/backup/password", {"current": TEST_PASSWORD, "new": "a-test-backup-pass", "confirm": "a-test-backup-pass"})
    (data_dir / "uploads").mkdir()
    (data_dir / "uploads" / "quote-logo.png").write_bytes(b"\x89PNG logo")
    db.expire_all()
    before = {
        "categories": [(c.id, c.name, c.archived) for c in db.scalars(select(Category).order_by(Category.id))],
        "quote_categories": [(c.id, c.name, c.kind, c.position, c.comments) for c in quote_svc.categories(db)],
        "items": count(db, QuoteTemplateItem),
    }
    assert count(db, Project) == 4 and count(db, Expense) > 10 and count(db, Quote) == 1 and count(db, AuditLog) > 5
    assert handover.entry_counts(data_dir)["projects"] == 4

    # The app is stopped, then the entries are cleared.
    db.close()
    app.state.engine.dispose()
    result = handover.clear_entries(data_dir)
    assert result["cleared"]["projects"] == 4 and result["cleared"]["quotes"] == 1
    assert result["logo_kept"] and result["aside"].is_dir()

    # The old database is beside it, whole, in case this was a mistake.
    old = sqlite3.connect(result["aside"] / "ridge.db")
    try:
        assert old.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert old.execute("SELECT count(*) FROM projects").fetchone()[0] == 4
        assert old.execute('SELECT count(*) FROM "user"').fetchone()[0] == 1
    finally:
        old.close()
    assert not list(data_dir.glob("ridge.db.fresh*"))

    # The app starts on the new database: empty of entries, with its set-up as it was.
    application = create_app(settings)
    try:
        with Session(application.state.engine) as fresh:
            for model in (Project, Expense, Worker, Quote, AuditLog, SessionRow, User):
                assert count(fresh, model) == 0, model.__name__
            assert get_setting(fresh, "business_name") == "Rock Ridge Builders"
            assert get_setting(fresh, "quote_tagline") == "FENCES AND DECKS"
            assert get_setting(fresh, "quote_total_note") == "* Plus HST"
            assert get_setting(fresh, backup.PASSWORD_KEY, "") == ""          # the next owner sets their own
            assert [(c.id, c.name, c.archived) for c in fresh.scalars(select(Category).order_by(Category.id))] == before["categories"]
            assert [(c.id, c.name, c.kind, c.position, c.comments) for c in quote_svc.categories(fresh)] == before["quote_categories"]
            assert count(fresh, QuoteTemplateItem) == before["items"]
            # The rules the database enforces itself are all there again.
            names = {row[0] for row in fresh.connection().exec_driver_sql("SELECT name FROM sqlite_master WHERE type = 'trigger'")}
            assert set(TRIGGERS) <= names
            # A new login, as at handover.
            fresh.add(User(username="owner", password_hash=TEST_HASH))
            fresh.commit()
        assert (data_dir / "uploads" / "quote-logo.png").read_bytes() == b"\x89PNG logo"

        with TestClient(application) as client:
            assert log_in(client).status_code == 303
            home = client.get("/")
            assert home.status_code == 200 and "0 active" in home.text
            form = client.get("/quotes/new").text
            assert "<strong>Gazebo</strong>" in form and 'value="Cedar posts"' in form
            assert 'name="number" value="1001"' in form        # numbering starts again
            assert "Dump fees" in client.get("/settings").text
            assert "Set the backup password" in client.get("/settings").text
        # Lists start from 1 again.
        with Session(application.state.engine) as fresh:
            project = Project(section="other", name="First real job")
            fresh.add(project)
            fresh.commit()
            assert project.id == 1
    finally:
        application.state.engine.dispose()


def test_clearing_twice_and_clearing_nothing(tmp_path, app, db):
    data_dir = app.state.settings.data_dir
    db.close()
    app.state.engine.dispose()
    first = handover.clear_entries(data_dir)
    assert all(count == 0 for count in first["cleared"].values()) and first["kept"]["categories"] == 12
    # Somewhere with no database at all is refused, not created.
    with pytest.raises(FileNotFoundError):
        handover.clear_entries(tmp_path / "nowhere")
