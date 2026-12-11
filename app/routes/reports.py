"""Reports and CSV exports."""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..auth import current_session
from ..db import get_db
from ..models import (
    Category,
    CustomerPayment,
    Expense,
    Project,
    SupplierPayment,
    WorkDay,
    Worker,
    WorkerPayment,
)
from ..services import exports
from ..services.totals import project_totals
from ..util import parse_date
from ..web import render, today_for

router = APIRouter(dependencies=[Depends(current_session)])


def _range(request: Request) -> tuple[date, date, str | None]:
    """The report period from the query string; defaults to this year so far."""
    day = today_for(request)
    q = request.query_params
    error = None
    try:
        start = parse_date(q.get("from")) or date(day.year, 1, 1)
        end = parse_date(q.get("to")) or day
    except ValueError as exc:
        start, end, error = date(day.year, 1, 1), day, str(exc)
    if end < start:
        start, end = end, start
    return start, end, error


def _total(db: Session, column, *where) -> int:
    return int(db.scalar(select(func.coalesce(func.sum(column), 0)).where(*where)))


@router.get("/reports")
def reports(request: Request, db: Session = Depends(get_db)):
    start, end, error = _range(request)

    projects = db.scalars(select(Project).order_by(Project.status, Project.section, Project.name)).all()
    totals = project_totals(db)

    in_range = (Expense.voided_at.is_(None), Expense.date >= start, Expense.date <= end)
    by_category = db.execute(
        select(Category.name, func.sum(Expense.amount_cents))
        .join(Expense, Expense.category_id == Category.id)
        .where(*in_range)
        .group_by(Category.id)
        .order_by(func.sum(Expense.amount_cents).desc())
    ).all()
    by_worker = db.execute(
        select(Worker.name, func.sum(WorkDay.half_days), func.sum(WorkDay.pay_cents))
        .join(WorkDay, WorkDay.worker_id == Worker.id)
        .where(WorkDay.status == "worked", WorkDay.date >= start, WorkDay.date <= end)
        .group_by(Worker.id)
        .order_by(Worker.name)
    ).all()

    money = {
        "customers": _total(
            db,
            CustomerPayment.amount_cents,
            CustomerPayment.voided_at.is_(None),
            CustomerPayment.date >= start,
            CustomerPayment.date <= end,
        ),
        "expenses_paid": _total(db, Expense.amount_cents, *in_range, Expense.pay_status == "paid"),
        "suppliers": _total(
            db,
            SupplierPayment.amount_cents,
            SupplierPayment.voided_at.is_(None),
            SupplierPayment.date >= start,
            SupplierPayment.date <= end,
        ),
        "workers": _total(
            db,
            WorkerPayment.amount_cents,
            WorkerPayment.voided_at.is_(None),
            WorkerPayment.date >= start,
            WorkerPayment.date <= end,
        ),
    }
    money["out"] = money["expenses_paid"] + money["suppliers"] + money["workers"]

    return render(
        request,
        "reports.html",
        nav="reports",
        title="Reports",
        start=start,
        end=end,
        filter_error=error,
        projects=projects,
        totals=totals,
        by_category=by_category,
        expenses_total=sum(row[1] for row in by_category),
        general_total=_total(db, Expense.amount_cents, *in_range, Expense.project_id.is_(None)),
        by_worker=[(name, half_days / 2, pay) for name, half_days, pay in by_worker],
        labour_total=sum(row[2] for row in by_worker),
        money=money,
    )


@router.get("/export/{name}.csv")
def export(name: str, request: Request, db: Session = Depends(get_db)):
    """One of the spreadsheets, for the period chosen on the Reports page."""
    start, end, _ = _range(request)
    found = exports.table(db, name, start, end)
    if found is None:
        raise HTTPException(status_code=404)
    header, rows = found
    filename = "projects.csv" if name == "projects" else f"{name}_{start.isoformat()}_{end.isoformat()}.csv"
    return Response(
        content=exports.csv_text(header, rows),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
