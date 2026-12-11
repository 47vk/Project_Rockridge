"""Each test gets its own app on its own empty database in a temporary folder."""
from __future__ import annotations

import re
import secrets

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.application import create_app
from app.auth import hash_password
from app.config import Settings
from app.models import User

# Generated per run; never a real password.
TEST_PASSWORD = secrets.token_urlsafe(18)
# Hashing is deliberately slow, so do it once for the whole run.
TEST_HASH = hash_password(TEST_PASSWORD)


def page_csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match, "no CSRF token on the page"
    return match.group(1)


def log_in(client: TestClient, password: str = TEST_PASSWORD):
    page = client.get("/login")
    token = re.search(r'name="login_csrf" value="([^"]+)"', page.text).group(1)
    return client.post(
        "/login",
        data={"login_csrf": token, "username": "owner", "password": password},
        follow_redirects=False,
    )


@pytest.fixture()
def app(tmp_path):
    settings = Settings(
        env="dev",
        data_dir=tmp_path,
        timezone="America/Toronto",
        session_idle_minutes=720,
        session_max_days=14,
        trust_proxy=False,
    )
    application = create_app(settings)
    with Session(application.state.engine) as db:
        db.add(User(username="owner", password_hash=TEST_HASH))
        db.commit()
    yield application
    application.state.engine.dispose()


@pytest.fixture()
def anon(app):
    """A browser that has not logged in."""
    with TestClient(app) as client:
        yield client


class Owner:
    """The logged-in owner's browser. Adds the CSRF token to every POST.

    Before each request it ends the test's own database transaction: the app takes the
    write lock for every request, so a transaction left open by the test would block it.
    Ending it also makes the test re-read rows, so it sees what the request changed.
    """

    def __init__(self, client: TestClient, db: Session):
        self.client = client
        self.db = db
        self.csrf = page_csrf(client.get("/").text)

    def get(self, url: str, **kwargs):
        self.db.rollback()
        return self.client.get(url, **kwargs)

    def post(self, url: str, data: dict | None = None, **kwargs):
        self.db.rollback()
        return self.client.post(url, data={"csrf_token": self.csrf, **(data or {})}, **kwargs)

    def post_without_token(self, url: str, data: dict):
        self.db.rollback()
        return self.client.post(url, data=data)


@pytest.fixture()
def db(app):
    with Session(app.state.engine) as session:
        yield session


@pytest.fixture()
def owner(app, db):
    with TestClient(app) as client:
        assert log_in(client).status_code == 303
        yield Owner(client, db)
