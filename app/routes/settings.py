"""Settings: business name, expense categories, password, sessions and backups."""
from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from ..auth import MIN_PASSWORD_LENGTH, current_session, hash_password, verify_password
from ..db import get_db, get_setting, set_setting
from ..models import Category, Expense, SessionRow, User
from ..services import backup, banking, deleting
from ..services.audit import audit, snapshot
from ..util import utcnow
from ..web import form_dict, get_or_404, redirect, render, today_for

router = APIRouter(dependencies=[Depends(current_session)])


@router.get("/settings")
def settings_page(request: Request, db: Session = Depends(get_db)):
    return render(
        request,
        "settings.html",
        nav="settings",
        title="Settings",
        business=get_setting(db, "business_name", "Ridge"),
        categories=db.scalars(select(Category).order_by(Category.archived, Category.id)).all(),
        # How many expenses sit under each category: one in use can be archived, not deleted.
        category_use=dict(db.execute(select(Expense.category_id, func.count()).group_by(Expense.category_id)).all()),
        sessions=db.scalars(select(SessionRow).order_by(SessionRow.last_seen.desc())).all(),
        current_hash=request.state.session_hash,
        min_password=MIN_PASSWORD_LENGTH,
        backup=backup.status(db, request.app.state.settings.data_dir),
        banking_start=banking.start_date(db),
        banking_card_opening=banking.card_opening(db),
        # What the two were before each change, so a move of the start date is never untraceable.
        banking_changes=banking.setting_changes(db),
    )


@router.post("/settings/business")
def business_update(request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)):
    name = f.get("business_name", "")[:60]
    if not name:
        return redirect(request, "/settings", "Enter the business name.", "error")
    set_setting(db, "business_name", name)
    audit(db, request, "update", entity="settings")
    db.commit()
    return redirect(request, "/settings", "Business name updated.")


def _category_taken(db: Session, name: str, exclude_id: int | None = None) -> bool:
    query = select(Category.id).where(func.lower(Category.name) == name.lower())
    if exclude_id is not None:
        query = query.where(Category.id != exclude_id)
    return db.scalar(query) is not None


@router.post("/settings/categories")
def category_create(request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)):
    name = f.get("name", "")[:60]
    if not name:
        return redirect(request, "/settings#categories", "Enter the category name.", "error")
    if _category_taken(db, name):
        return redirect(request, "/settings#categories", f"{name} already exists.", "error")
    category = Category(name=name)
    db.add(category)
    audit(db, request, "create", category)
    db.commit()
    return redirect(request, "/settings#categories", f"{name} added.")


@router.post("/settings/categories/{cid}")
def category_update(
    cid: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    category = get_or_404(db, Category, cid)
    name = f.get("name", "")[:60]
    if not name:
        return redirect(request, "/settings#categories", "Enter the category name.", "error")
    if _category_taken(db, name, exclude_id=cid):
        return redirect(request, "/settings#categories", f"{name} already exists.", "error")
    before = snapshot(category)
    category.name = name
    category.archived = bool(f.get("archived"))
    audit(db, request, "update", category, before=before)
    db.commit()
    return redirect(request, "/settings#categories", "Category updated.")


@router.post("/settings/categories/{cid}/delete")
def category_delete(cid: int, request: Request, db: Session = Depends(get_db)):
    """Delete an expense category that nothing uses. One with expenses under it is archived instead."""
    category = get_or_404(db, Category, cid)
    used = deleting.category_in_use(db, category)
    if used:
        return redirect(
            request, "/settings#categories",
            f"{category.name} has {used} expense{'s' if used != 1 else ''} under it, so it cannot be deleted. "
            "Archive it instead.", "error",
        )
    name = category.name
    deleting.delete_entry(db, request, category)
    db.commit()
    return redirect(request, "/settings#categories", f"{name} deleted.")


@router.post("/settings/password")
def password_change(request: Request, db: Session = Depends(get_db), f_raw: dict = Depends(form_dict)):
    user = db.scalar(select(User))
    if user is None or not verify_password(user.password_hash, f_raw.get("current", "")):
        return redirect(request, "/settings#password", "The current password is wrong.", "error")
    new = f_raw.get("new", "")
    if len(new) < MIN_PASSWORD_LENGTH:
        return redirect(
            request, "/settings#password", f"Use at least {MIN_PASSWORD_LENGTH} characters.", "error"
        )
    if new != f_raw.get("confirm", ""):
        return redirect(request, "/settings#password", "The two new passwords do not match.", "error")
    user.password_hash = hash_password(new)
    # Every other device has to log in again with the new password.
    db.execute(delete(SessionRow).where(SessionRow.id_hash != request.state.session_hash))
    audit(db, request, "password_change", entity="user", entity_id=user.id)
    db.commit()
    return redirect(request, "/settings#password", "Password changed. Other devices were logged out.")


def _login_password_ok(db: Session, typed: str) -> bool:
    user = db.scalar(select(User))
    return user is not None and verify_password(user.password_hash, typed)


@router.post("/settings/backup/password")
def backup_password_set(request: Request, db: Session = Depends(get_db), f_raw: dict = Depends(form_dict)):
    """Set or change the password that opens a downloaded backup."""
    if not _login_password_ok(db, f_raw.get("current", "")):
        return redirect(request, "/settings#backup", "The login password is wrong.", "error")
    new = f_raw.get("new", "")
    if len(new) < backup.MIN_BACKUP_PASSWORD:
        return redirect(
            request, "/settings#backup",
            f"Use at least {backup.MIN_BACKUP_PASSWORD} characters for the backup password.", "error",
        )
    if new != f_raw.get("confirm", ""):
        return redirect(request, "/settings#backup", "The two backup passwords do not match.", "error")
    set_setting(db, backup.PASSWORD_KEY, new)
    audit(db, request, "backup_password_change", entity="settings")
    db.commit()
    return redirect(
        request, "/settings#backup",
        "Backup password saved. Write it down somewhere safe: without it a backup cannot be opened.",
    )


@router.post("/settings/backup/download")
def backup_download(request: Request, db: Session = Depends(get_db), f_raw: dict = Depends(form_dict)):
    """A fresh full backup, made now, as one zip that opens with the backup password."""
    settings = request.app.state.settings
    if not _login_password_ok(db, f_raw.get("current", "")):
        return redirect(request, "/settings#backup", "The login password is wrong.", "error")
    password = get_setting(db, backup.PASSWORD_KEY, "")
    if not password:
        return redirect(request, "/settings#backup", "Set the backup password first.", "error")

    # Built in a private temporary folder and removed once it has been sent, so nothing
    # stays on the server afterwards.
    handle, name = tempfile.mkstemp(prefix="ridge-backup-", suffix=".zip")
    path = Path(name)
    try:
        with os.fdopen(handle, "wb") as out:
            backup.write_backup(
                out, db=db, db_path=settings.db_path, data_dir=settings.data_dir,
                password=password, work_dir=path.parent, zone=settings.timezone,
            )
        set_setting(db, backup.LAST_DOWNLOAD_KEY, utcnow().isoformat())
        audit(db, request, "backup_download", entity="backup")
        db.commit()
    except Exception:
        logging.getLogger("ridge").exception("The full backup could not be made")
        path.unlink(missing_ok=True)
        db.rollback()
        return redirect(
            request, "/settings#backup",
            "The backup could not be made. Nothing was downloaded; try again.", "error",
        )
    return FileResponse(
        path,
        media_type="application/zip",
        filename=f"ridge-backup-{today_for(request).isoformat()}.zip",
        background=BackgroundTask(path.unlink, missing_ok=True),
    )


@router.post("/settings/logout-all")
def logout_everywhere(request: Request, db: Session = Depends(get_db)):
    db.execute(delete(SessionRow))
    audit(db, request, "logout_everywhere", entity="sessions")
    db.commit()
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(request.app.state.settings.cookie_name, path="/")
    return response
