"""Balances and project totals.

Nothing here is stored: every figure is summed from the entries each time, so the
totals cannot drift out of step with them. Voided entries are always left out.
"""
from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from ..models import (
    CustomerPayment,
    Expense,
    House,
    Project,
    Supplier,
    SupplierPayment,
    WorkDay,
    Worker,
    WorkerPayment,
)


def _sum_by(db: Session, key_col, sum_col, *where) -> dict[int, int]:
    rows = db.execute(
        select(key_col, func.coalesce(func.sum(sum_col), 0)).where(*where).group_by(key_col)
    ).all()
    return {key: int(total) for key, total in rows}


def project_totals(db: Session) -> dict[int, dict]:
    """Per project: price, received, owes, expenses, labour, cost and profit (all cents)."""
    expenses = _sum_by(
        db,
        Expense.project_id,
        Expense.amount_cents,
        Expense.voided_at.is_(None),
        Expense.project_id.is_not(None),
    )
    labour = _sum_by(
        db,
        WorkDay.project_id,
        WorkDay.pay_cents,
        WorkDay.status == "worked",
        WorkDay.project_id.is_not(None),
    )
    received = _sum_by(
        db, CustomerPayment.project_id, CustomerPayment.amount_cents, CustomerPayment.voided_at.is_(None)
    )
    # A multiple-house project has no price of its own: its price is the sum of its houses'.
    house_prices = _sum_by(db, House.project_id, House.price_cents, House.price_cents.is_not(None))
    out: dict[int, dict] = {}
    for pid, price, fence_type in db.execute(
        select(Project.id, Project.price_cents, Project.fence_type)
    ).all():
        if fence_type == "multiple":
            price = house_prices.get(pid)  # None until at least one house has a price
        spent = expenses.get(pid, 0)
        work = labour.get(pid, 0)
        got = received.get(pid, 0)
        cost = spent + work
        out[pid] = {
            "price": price,
            "received": got,
            "owes": None if price is None else price - got,
            "expenses": spent,
            "labour": work,
            "cost": cost,
            "profit": None if price is None else price - cost,
        }
    return out


def house_finance(db: Session, project: Project) -> dict:
    """House-by-house figures for a multiple-house project, in house-number order.

    Each house has its own customer, price and payments. Costs are shared out like this:
    an expense tagged to a house is that house's own; everything else on the project
    (untagged expenses and all labour) is split equally between the houses. The split
    is exact to the cent, so the houses always add up to the project.
    """
    houses = project.houses_sorted
    payments = db.scalars(
        select(CustomerPayment)
        .where(CustomerPayment.project_id == project.id)
        .options(selectinload(CustomerPayment.edits))
        .order_by(CustomerPayment.date, CustomerPayment.id)
    ).all()
    own_costs = _sum_by(
        db,
        Expense.house_id,
        Expense.amount_cents,
        Expense.project_id == project.id,
        Expense.voided_at.is_(None),
        Expense.house_id.is_not(None),
    )
    shared_expenses = int(
        db.scalar(
            select(func.coalesce(func.sum(Expense.amount_cents), 0)).where(
                Expense.project_id == project.id,
                Expense.voided_at.is_(None),
                Expense.house_id.is_(None),
            )
        )
    )
    labour = int(
        db.scalar(
            select(func.coalesce(func.sum(WorkDay.pay_cents), 0)).where(
                WorkDay.project_id == project.id, WorkDay.status == "worked"
            )
        )
    )

    pool = shared_expenses + labour
    count = len(houses)
    base, extra = divmod(pool, count) if count else (0, 0)

    rows = []
    for index, house in enumerate(houses):
        # Oldest first to build the running total, then shown newest first.
        entries, received = [], 0
        for payment in payments:
            if payment.house_id == house.id:
                if payment.voided_at is None:
                    received += payment.amount_cents
                entries.append({"p": payment, "running": received})
        entries.reverse()
        own = own_costs.get(house.id, 0)
        share = base + (1 if index < extra else 0)
        cost = own + share
        price = house.price_cents
        rows.append(
            {
                "house": house,
                "price": price,
                "received": received,
                "pending": None if price is None else price - received,
                "payments": entries,
                "paid_count": sum(1 for e in entries if e["p"].voided_at is None),
                "own_cost": own,
                "shared_cost": share,
                "cost": cost,
                "profit": None if price is None else price - cost,
            }
        )
    return {
        "rows": rows,
        # Payments saved before the project was split by house, still to be given one.
        "unassigned": [p for p in reversed(payments) if p.house_id is None],
        "shared_expenses": shared_expenses,
        "labour": labour,
    }


def worker_balances(db: Session) -> dict[int, dict]:
    """Per worker: pay earned on confirmed days, payments made, and the balance owed."""
    earned = _sum_by(db, WorkDay.worker_id, WorkDay.pay_cents, WorkDay.status == "worked")
    paid = _sum_by(
        db, WorkerPayment.worker_id, WorkerPayment.amount_cents, WorkerPayment.voided_at.is_(None)
    )
    out = {}
    for (wid,) in db.execute(select(Worker.id)).all():
        e, p = earned.get(wid, 0), paid.get(wid, 0)
        out[wid] = {"earned": e, "paid": p, "balance": e - p}
    return out


def supplier_balances(db: Session) -> dict[int, dict]:
    """Per supplier: purchases on account, payments made, and the balance owed."""
    bought = _sum_by(
        db,
        Expense.supplier_id,
        Expense.amount_cents,
        Expense.voided_at.is_(None),
        Expense.pay_status == "on_account",
        Expense.supplier_id.is_not(None),
    )
    paid = _sum_by(
        db,
        SupplierPayment.supplier_id,
        SupplierPayment.amount_cents,
        SupplierPayment.voided_at.is_(None),
    )
    out = {}
    for (sid,) in db.execute(select(Supplier.id)).all():
        b, p = bought.get(sid, 0), paid.get(sid, 0)
        out[sid] = {"purchased": b, "paid": p, "balance": b - p}
    return out
