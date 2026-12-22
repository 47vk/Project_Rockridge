"""Home: the two section cards, client payments so far, what is owed, and today's crew."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from ..auth import current_session
from ..db import get_db
from ..models import Expense, Project, WorkDay
from ..services import banking
from ..services.totals import project_totals, supplier_balances, worker_balances
from ..util import monday_of
from ..web import render, today_for

router = APIRouter(dependencies=[Depends(current_session)])


@router.get("/")
def home(request: Request, db: Session = Depends(get_db)):
    day = today_for(request)
    totals = project_totals(db)
    projects = db.scalars(select(Project).order_by(Project.name)).all()

    cards = {}
    for key in ("fence", "other"):
        in_section = [p for p in projects if p.section == key]
        cards[key] = {
            "active": sum(1 for p in in_section if p.status == "active"),
            "done": sum(1 for p in in_section if p.status == "done"),
        }

    # Client payments, cumulative across every project.
    clients = {
        "agreed": sum(t["price"] or 0 for t in totals.values()),
        "received": sum(t["received"] for t in totals.values()),
        "owed": sum(max(t["owes"] or 0, 0) for t in totals.values()),
    }
    # One row per project that is still running or still owed money, most owed first.
    client_rows = [
        {"p": p, "t": totals[p.id]}
        for p in projects
        if p.status == "active" or (totals[p.id]["owes"] or 0) > 0
    ]
    client_rows.sort(key=lambda row: -(row["t"]["owes"] or 0))

    owed_workers = sum(max(b["balance"], 0) for b in worker_balances(db).values())
    owed_suppliers = sum(max(b["balance"], 0) for b in supplier_balances(db).values())
    book = banking.book(db)

    crew = db.scalars(
        select(WorkDay)
        .where(WorkDay.date == day)
        .options(joinedload(WorkDay.worker), joinedload(WorkDay.project))
        .order_by(WorkDay.worker_id, WorkDay.id)
    ).all()
    crew.sort(key=lambda e: e.worker.name.lower())

    unconfirmed, earliest = db.execute(
        select(func.count(), func.min(WorkDay.date)).where(
            WorkDay.status == "planned", WorkDay.date < day
        )
    ).one()

    recent = db.scalars(
        select(Expense)
        .where(Expense.voided_at.is_(None))
        .options(joinedload(Expense.project), joinedload(Expense.category), joinedload(Expense.supplier))
        .order_by(Expense.date.desc(), Expense.id.desc())
        .limit(6)
    ).all()

    return render(
        request,
        "home.html",
        nav="home",
        title="Home",
        cards=cards,
        clients=clients,
        client_rows=client_rows,
        owed_workers=owed_workers,
        owed_suppliers=owed_suppliers,
        bank={"cash": book.balance("cash"), "digital": book.balance("digital")},
        crew=crew,
        unconfirmed=unconfirmed,
        unconfirmed_week=monday_of(earliest) if earliest else None,
        recent=recent,
    )
