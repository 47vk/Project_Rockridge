"""Shared pieces for the page routes: templates, redirects, flash messages, form helpers."""
from __future__ import annotations

import json
import secrets
from datetime import date
from pathlib import Path
from urllib.parse import quote, unquote

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from . import methods
from .config import get_settings
from .models import FormToken, rate_text
from .money import format_cents, parse_cents, plain_amount
from .util import MAX_ID, parse_date, today, utcnow

APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
FLASH_COOKIE = "ridge_flash"

SECTIONS = {"fence": "Fences", "other": "Other projects"}
METHOD_LABELS = methods.LABELS  # every way of paying, by its code: see methods.py
NAV = [
    ("home", "Home", "/"),
    ("banking", "Banking", "/banking"),
    ("fence", "Fences", "/projects/fence"),
    ("other", "Other projects", "/projects/other"),
    ("quotes", "Quotes", "/quotes"),
    ("invoices", "Invoices", "/invoices"),
    ("schedule", "Schedule", "/schedule"),
    ("workers", "Workers", "/workers"),
    ("suppliers", "Suppliers", "/suppliers"),
    ("expenses", "Expenses", "/expenses"),
    ("reports", "Reports", "/reports"),
]
PROJECT_TABS = [
    ("overview", "Overview", ""),
    ("finance", "Finance", "/finance"),
    ("expenses", "Expenses", "/expenses"),
    ("labour", "Labour", "/labour"),
]

def _local_datetime(moment) -> str:
    """A stored UTC time shown in the business's own timezone: 'Dec 8, 2026, 2:15 PM'."""
    if moment is None:
        return ""
    try:
        from zoneinfo import ZoneInfo

        moment = moment.astimezone(ZoneInfo(get_settings().timezone))
    except Exception:  # tz database missing: show it as stored
        pass
    hour = moment.hour % 12 or 12
    return f"{moment:%b} {moment.day}, {moment.year}, {hour}:{moment:%M} {'AM' if moment.hour < 12 else 'PM'}"


templates = Jinja2Templates(directory=str(APP_DIR / "templates"))
templates.env.filters.update(
    localtime=_local_datetime,
    money=format_cents,
    amount=plain_amount,
    longdate=lambda d: f"{d:%b} {d.day}, {d.year}" if d else "",
    shortdate=lambda d: f"{d:%b} {d.day}" if d else "",
    dow=lambda d: f"{d:%a}" if d else "",
)
templates.env.globals.update(
    SECTIONS=SECTIONS,
    METHOD_LABELS=METHOD_LABELS,
    # What each "How it was paid" box offers: method_choices(methods.PAID_OUT), or with
    # an existing entry's own value added when it is not one of them.
    method_choices=methods.choices,
    FROM_CLIENT=methods.FROM_CLIENT,
    PAID_OUT=methods.PAID_OUT,
    TO_WORKER=methods.TO_WORKER,
    BY_HAND=methods.BY_HAND,
    NAV=NAV,
    PROJECT_TABS=PROJECT_TABS,
    rate_text=rate_text,
    new_form_token=lambda: secrets.token_urlsafe(16),
)


def today_for(request: Request) -> date:
    return today(request.app.state.settings.timezone)


def _asset_version() -> str:
    """Changes whenever a static file changes, so browsers never show a stale stylesheet."""
    return str(int(max(p.stat().st_mtime for p in STATIC_DIR.iterdir())))


def render(request: Request, name: str, status_code: int = 200, **ctx):
    raw = request.cookies.get(FLASH_COOKIE)
    flash = None
    if raw:
        try:
            flash = json.loads(unquote(raw))
        except ValueError:
            flash = None
    session = getattr(request.state, "session", None)
    context = {
        "csrf_token": session.csrf if session else "",
        "flash": flash,
        "today": today_for(request),
        "business_name": getattr(request.state, "business_name", "Ridge"),
        "nav": "",
        "asset_v": _asset_version(),
    }
    context.update(ctx)
    response = templates.TemplateResponse(request, name, context, status_code=status_code)
    if raw:
        response.delete_cookie(FLASH_COOKIE, path="/")
    return response


def redirect(request: Request, url: str, msg: str | None = None, kind: str = "ok"):
    """Redirect after a POST, optionally carrying a one-time message to the next page."""
    response = RedirectResponse(url, status_code=303)
    if msg:
        response.set_cookie(
            FLASH_COOKIE,
            quote(json.dumps({"k": kind, "m": msg})),
            max_age=60,
            httponly=True,
            samesite="strict",
            secure=request.app.state.settings.is_prod,
            path="/",
        )
    return response


def safe_next(url: str | None, default: str) -> str:
    """Only ever redirect to a path on this site."""
    url = (url or "").strip()
    if url.startswith("/") and not url.startswith("//") and "\\" not in url:
        return url
    return default


RAW_FIELDS = {"password", "current", "new", "confirm"}  # passwords are never trimmed


async def form_dict(request: Request) -> dict[str, str]:
    """The submitted form as a plain dict of stripped strings."""
    form = await request.form()
    return {
        key: value if key in RAW_FIELDS else value.strip()
        for key, value in form.items()
        if isinstance(value, str)
    }


def get_or_404(db: Session, model, row_id: int):
    # A number the database could not hold has no row under it (and cannot even be asked for).
    row = db.get(model, row_id) if 0 < row_id <= MAX_ID else None
    if row is None:
        raise HTTPException(status_code=404)
    return row


def consume_form_token(db: Session, token: str | None) -> bool:
    """False when this form was already saved once (a retried or double submit)."""
    if not token:
        return True
    if db.get(FormToken, token) is not None:
        return False
    db.add(FormToken(token=token[:64]))
    db.flush()
    return True


IN_FUTURE = "The date cannot be in the future: enter it on the day the money moves."


def check_day(day: date, today: date, current: date | None = None) -> date:
    """A payment or an expense is dated today or earlier. Raises ValueError otherwise.

    Banking counts an entry from the moment it is saved, so one dated ahead would sit in
    today's balance before the money has moved (and a year typed wrong would do the same).
    An entry that already has a later date, saved before this was the rule, may keep it:
    `current` is the date it has now.
    """
    if day > today and day != current:
        raise ValueError(IN_FUTURE)
    return day


def parse_payment(
    f: dict[str, str],
    offered: tuple[str, ...],
    today: date,
    current: str | None = None,
    existing: bool = False,
    current_day: date | None = None,
    optional: bool = False,
) -> tuple[date, int, str | None, str]:
    """Date, amount, method and note from a payment form. Raises ValueError.

    The date is `today` or earlier (see check_day). How it was paid must be one of
    `offered`: Banking counts every payment as cash or digital, so a new one cannot leave
    it unsaid. A payment that already exists may keep the values it has, even no method
    (`existing`, `current`, `current_day`). `optional` is for the one kind of entry that
    need not say how: money moved by hand between Cash and Digital.
    """
    day = parse_date(f.get("date"))
    if day is None:
        raise ValueError("Enter the payment date.")
    check_day(day, today, current_day)
    cents = parse_cents(f.get("amount"))
    method = methods.read(f, offered, current, existing, optional)
    return day, cents, method, f.get("note", "")[:500]


def void_row(row, reason: str) -> None:
    row.voided_at = utcnow()
    row.void_reason = reason[:300]
