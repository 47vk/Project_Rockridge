"""Builds the FastAPI app. Tests call create_app() with their own settings."""
from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import auth
from .config import Settings, get_settings
from .db import init_db, make_engine
from .routes import banking as banking_routes
from .routes import expenses, home, invoices, projects, quotes, removal, reports, schedule
from .routes import settings as settings_routes
from .routes import suppliers, workers
from .services import banking
from .util import today
from .web import STATIC_DIR

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), geolocation=(), microphone=()",
}


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    engine = make_engine(settings.db_path)
    init_db(engine)
    # Banking counts entries from the day it is first switched on (changeable in Settings).
    with Session(engine) as db:
        banking.ensure_start(db, today(settings.timezone))
        db.commit()

    # No /docs, /redoc or /openapi.json: there is no public API to describe.
    app = FastAPI(title="Ridge", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.engine = engine
    app.state.SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        is_pdf = response.headers.get("content-type", "").startswith("application/pdf")
        for name, value in SECURITY_HEADERS.items():
            # A PDF is shown by the browser's own viewer, which a page policy or a framing
            # ban written for web pages can stop from loading. Neither protects a PDF.
            if is_pdf and name in ("Content-Security-Policy", "X-Frame-Options"):
                continue
            response.headers.setdefault(name, value)
        if not request.url.path.startswith("/static/"):
            # Pages hold pay and customer details: never keep them in a browser cache.
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.exception_handler(auth.NeedLogin)
    async def need_login(request: Request, exc: auth.NeedLogin):
        return RedirectResponse("/login", status_code=303)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        text_by_status = {403: "Forbidden", 404: "Not found"}
        return PlainTextResponse(
            text_by_status.get(exc.status_code, "Error"), status_code=exc.status_code
        )

    @app.exception_handler(RequestValidationError)
    async def bad_request(request: Request, exc: RequestValidationError):
        return PlainTextResponse("Not found", status_code=404)

    @app.exception_handler(OverflowError)
    async def out_of_range(request: Request, exc: OverflowError):
        # A number or a date in the address that nothing could be stored under: an entry
        # number of thirty digits, a week in the year 9999. There is no such page.
        return PlainTextResponse("Not found", status_code=404)

    @app.get("/healthz", include_in_schema=False)
    def healthz():
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return PlainTextResponse("ok")

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    app.include_router(auth.public)
    app.include_router(auth.protected)
    for module in (
        home, banking_routes, projects, quotes, invoices, expenses, schedule, workers, suppliers, reports,
        settings_routes, removal,
    ):
        app.include_router(module.router)
    return app
