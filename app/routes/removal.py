"""Deleting a project, house, worker or supplier, and the History page that lists what
has been deleted.

Each of these gets a page of its own before anything happens. It says what would be
deleted, what would be kept and where it would go, or, when money entries under it mean
it cannot be deleted, why not and what to do instead. The name has to be typed to
confirm, on top of the usual alert.

The rule behind it is in services/deleting.py: deleting one of these never removes or
changes money that involves someone else.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from ..auth import current_session
from ..db import get_db
from ..models import House, Project, Supplier, Worker
from ..services import deleting
from ..util import to_int
from ..web import form_dict, get_or_404, redirect, render

router = APIRouter(dependencies=[Depends(current_session)])


def _same(typed: str, name: str) -> bool:
    """The typed name matches, ignoring capitals and extra spaces."""
    return " ".join(typed.lower().split()) == " ".join(name.lower().split())


def _places(obj) -> dict:
    """Where each kind of thing lives in the app: its tab, its page, and where to land afterwards."""
    if isinstance(obj, Project):
        return {"nav": obj.section, "what": "project", "back": f"/project/{obj.id}/edit",
                "home": f"/project/{obj.id}", "action": f"/project/{obj.id}/delete", "after": f"/projects/{obj.section}"}
    if isinstance(obj, House):
        return {"nav": obj.project.section, "what": "house", "back": f"/project/{obj.project_id}/finance",
                "home": f"/project/{obj.project_id}/finance", "action": f"/houses/{obj.id}/delete",
                "after": f"/project/{obj.project_id}/finance"}
    if isinstance(obj, Worker):
        return {"nav": "workers", "what": "worker", "back": f"/workers/{obj.id}", "home": f"/workers/{obj.id}",
                "action": f"/workers/{obj.id}/delete", "after": "/workers"}
    return {"nav": "suppliers", "what": "supplier", "back": f"/suppliers/{obj.id}", "home": f"/suppliers/{obj.id}",
            "action": f"/suppliers/{obj.id}/delete", "after": "/suppliers"}


def _page(request: Request, db: Session, obj, f: dict | None = None, errors: list[str] | None = None,
          status_code: int = 200):
    place = _places(obj)
    return render(
        request,
        "delete_confirm.html",
        status_code=status_code,
        nav=place["nav"],
        title=f"Delete {deleting.label(obj)}",
        what=place["what"],
        label=deleting.label(obj),
        confirm_name=deleting.confirm_name(obj),
        plan=deleting.plan_for(db, obj),
        action=place["action"],
        back=place["back"],
        home=place["home"],
        f=f or {},
        errors=errors or [],
    )


def _delete(request: Request, db: Session, obj, f: dict):
    place = _places(obj)
    plan = deleting.plan_for(db, obj)
    if not plan.allowed:
        # The page explains why and what to do instead; nothing was changed.
        return _page(request, db, obj, f, status_code=409)
    name = deleting.confirm_name(obj)
    if not _same(f.get("confirm_name", ""), name):
        return _page(
            request, db, obj, f,
            [f'Type "{name}" exactly, to confirm this is the {place["what"]} you mean to delete.'], 400,
        )
    whole = deleting.label(obj)
    done = deleting.delete_with_plan(db, request, obj, f.get("reason", "")[:300])
    db.commit()
    message = f"{whole} deleted."
    if done.kept:
        message += " Kept: " + "; ".join(group.phrase for group in done.kept) + "."
    return redirect(request, place["after"], message + " It is listed in the history.")


@router.get("/project/{pid}/delete")
def project_delete_page(pid: int, request: Request, db: Session = Depends(get_db)):
    return _page(request, db, get_or_404(db, Project, pid))


@router.post("/project/{pid}/delete")
def project_delete(pid: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)):
    return _delete(request, db, get_or_404(db, Project, pid), f)


@router.get("/houses/{hid}/delete")
def house_delete_page(hid: int, request: Request, db: Session = Depends(get_db)):
    return _page(request, db, get_or_404(db, House, hid))


@router.post("/houses/{hid}/delete")
def house_delete(hid: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)):
    return _delete(request, db, get_or_404(db, House, hid), f)


@router.get("/workers/{wid}/delete")
def worker_delete_page(wid: int, request: Request, db: Session = Depends(get_db)):
    return _page(request, db, get_or_404(db, Worker, wid))


@router.post("/workers/{wid}/delete")
def worker_delete(wid: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)):
    return _delete(request, db, get_or_404(db, Worker, wid), f)


@router.get("/suppliers/{sid}/delete")
def supplier_delete_page(sid: int, request: Request, db: Session = Depends(get_db)):
    return _page(request, db, get_or_404(db, Supplier, sid))


@router.post("/suppliers/{sid}/delete")
def supplier_delete(sid: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)):
    return _delete(request, db, get_or_404(db, Supplier, sid), f)


PAGE = 100


@router.get("/history")
def history_page(request: Request, db: Session = Depends(get_db)):
    """What has been deleted, most recent first. Lines here cannot be changed or removed."""
    q = request.query_params
    kind = q.get("kind", "")
    text = q.get("q", "").strip()[:80]
    rows = deleting.history(db, kind=kind, text=text, before_id=to_int(q.get("before")), limit=PAGE + 1)
    return render(
        request,
        "history.html",
        nav="settings",
        title="History",
        rows=rows[:PAGE],
        older=rows[PAGE - 1]["id"] if len(rows) > PAGE else None,
        kinds=deleting.history_kinds(db),
        kind=kind,
        text=text,
    )
