"""Login, server-side sessions and CSRF protection."""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from datetime import timedelta

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from .db import get_db, get_setting
from .models import SessionRow, User
from .util import utcnow
from .web import form_dict, render

MIN_PASSWORD_LENGTH = 14
MAX_FAILS = 5
LOGIN_CSRF_COOKIE = "ridge_login_csrf"

_hasher = PasswordHasher()
# Verified against when the username is unknown, so both cases take the same time.
_DUMMY_HASH = _hasher.hash("no-such-user-placeholder")


class NeedLogin(Exception):
    """Raised when a page needs a logged-in session and there is none."""


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _same_token(sent: str, kept: str) -> bool:
    """Compare two tokens without giving away where they differ. As bytes: text holding
    a character outside ASCII cannot be compared directly, and a forged form may hold one."""
    return hmac.compare_digest(sent.encode("utf-8", "replace"), kept.encode("utf-8", "replace"))


_COMMON_NAME = re.compile(r"(?:^|,)\s*CN=((?:\\.|[^,\\])+)")


def device_name(subject: str) -> str:
    """The device's name out of its certificate's subject.

    Caddy passes the whole subject, such as 'CN=Office laptop,O=Ridge devices'; the name
    is the CN part. Anything in another shape is shown as it came.
    """
    found = _COMMON_NAME.search(subject)
    name = re.sub(r"\\(.)", r"\1", found.group(1)) if found else subject
    return name.strip()[:80]


def client_info(request: Request) -> tuple[str, str, str]:
    """Device name, client address and browser. Proxy headers count only behind Caddy."""
    if request.app.state.settings.trust_proxy:
        device = device_name(request.headers.get("x-ridge-device", ""))
        ip = request.headers.get("x-forwarded-for", "").split(",")[0].strip()[:60]
    else:
        device = "local"
        ip = request.client.host if request.client else ""
    return device, ip, request.headers.get("user-agent", "")[:200]


def create_session(db: Session, request: Request) -> str:
    """Start a session and return the cookie value. Only its hash is stored."""
    settings = request.app.state.settings
    token = secrets.token_urlsafe(32)
    device, ip, agent = client_info(request)
    now = utcnow()
    db.add(
        SessionRow(
            id_hash=_hash_token(token),
            csrf=secrets.token_urlsafe(24),
            created_at=now,
            last_seen=now,
            expires_at=now + timedelta(days=settings.session_max_days),
            device=device,
            ip=ip,
            user_agent=agent,
        )
    )
    return token


async def _csrf_form_token(request: Request) -> str:
    if request.method != "POST":
        return ""
    form = await request.form()
    value = form.get("csrf_token", "")
    return value if isinstance(value, str) else ""


def current_session(
    request: Request,
    db: Session = Depends(get_db),
    form_token: str = Depends(_csrf_form_token),
) -> SessionRow:
    """Require a live session on every protected page, and a CSRF token on every POST."""
    settings = request.app.state.settings
    token = request.cookies.get(settings.cookie_name)
    if not token:
        raise NeedLogin()
    session = db.get(SessionRow, _hash_token(token))
    now = utcnow()
    if session is None:
        raise NeedLogin()
    idle_limit = timedelta(minutes=settings.session_idle_minutes)
    if session.expires_at <= now or now - session.last_seen > idle_limit:
        db.delete(session)
        db.commit()
        raise NeedLogin()
    if request.method == "POST" and not _same_token(form_token, session.csrf):
        raise HTTPException(status_code=403)
    if now - session.last_seen > timedelta(seconds=60):
        session.last_seen = now
        db.commit()
    request.state.session = session
    request.state.session_hash = session.id_hash
    request.state.business_name = get_setting(db, "business_name", "Ridge")
    return session


public = APIRouter()
protected = APIRouter(dependencies=[Depends(current_session)])


def _login_page(request: Request, error: str | None = None, username: str = "", status_code: int = 200):
    token = request.cookies.get(LOGIN_CSRF_COOKIE) or secrets.token_urlsafe(24)
    response = render(
        request, "login.html", status_code=status_code, login_csrf=token, error=error, username=username
    )
    response.set_cookie(
        LOGIN_CSRF_COOKIE,
        token,
        httponly=True,
        samesite="strict",
        secure=request.app.state.settings.is_prod,
        path="/login",
    )
    return response


@public.get("/login")
def login_form(request: Request, db: Session = Depends(get_db)):
    request.state.business_name = get_setting(db, "business_name", "Ridge")
    return _login_page(request)


@public.post("/login")
def login(request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)):
    request.state.business_name = get_setting(db, "business_name", "Ridge")
    cookie_token = request.cookies.get(LOGIN_CSRF_COOKIE, "")
    if not cookie_token or not _same_token(f.get("login_csrf", ""), cookie_token):
        return _login_page(request, "Your login page expired. Try again.", status_code=400)

    username = f.get("username", "").lower()
    password = f.get("password", "")
    user = db.scalar(select(User).where(User.username == username))
    now = utcnow()

    if user is not None and user.locked_until is not None and user.locked_until > now:
        minutes = max(1, int((user.locked_until - now).total_seconds() // 60) + 1)
        return _login_page(
            request, f"Too many failed attempts. Try again in {minutes} minutes.", username, 429
        )

    if user is None:
        verify_password(_DUMMY_HASH, password)
        ok = False
    else:
        ok = verify_password(user.password_hash, password)

    if not ok:
        if user is not None:
            user.failed_logins += 1
            if user.failed_logins >= MAX_FAILS:
                minutes = min(15 * 2 ** (user.failed_logins - MAX_FAILS), 240)
                user.locked_until = now + timedelta(minutes=minutes)
            db.commit()
        return _login_page(request, "Wrong username or password.", username, 401)

    user.failed_logins = 0
    user.locked_until = None
    token = create_session(db, request)
    db.commit()

    settings = request.app.state.settings
    response = RedirectResponse("/", status_code=303)
    response.set_cookie(
        settings.cookie_name,
        token,
        max_age=settings.session_max_days * 86400,
        httponly=True,
        samesite="strict",
        secure=settings.is_prod,
        path="/",
    )
    response.delete_cookie(LOGIN_CSRF_COOKIE, path="/login")
    return response


@protected.post("/logout")
def logout(request: Request, db: Session = Depends(get_db)):
    db.execute(delete(SessionRow).where(SessionRow.id_hash == request.state.session_hash))
    db.commit()
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(request.app.state.settings.cookie_name, path="/")
    return response
