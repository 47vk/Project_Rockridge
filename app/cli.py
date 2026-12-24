"""Command line.

    python -m app.cli init-user        create the single owner login
    python -m app.cli set-password     reset the password and log every device out
    python -m app.cli seed-demo        fill an empty database with sample data
    python -m app.cli clear-entries    before handover: clear what was entered, keep the set-up
                                       (stop the app first; the old database is kept beside it)
"""
from __future__ import annotations

import argparse
import getpass
import os
import sys
from datetime import date, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from .auth import MIN_PASSWORD_LENGTH, hash_password
from .config import get_settings
from .db import init_db, make_engine
from .models import (
    Category,
    CustomerPayment,
    Expense,
    House,
    Project,
    SessionRow,
    Supplier,
    SupplierPayment,
    User,
    Worker,
    WorkerPayment,
)
from .services.schedule import plan_day, set_day
from .util import monday_of, today


def _open() -> tuple[Session, object]:
    settings = get_settings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    engine = make_engine(settings.db_path)
    init_db(engine)
    return Session(engine), settings


def _ask_password(settings) -> str:
    # Development shortcut only: a password supplied in .env, so setup can be scripted.
    preset = os.environ.get("RIDGE_INIT_PASSWORD") if not settings.is_prod else None
    if preset:
        password = preset
    else:
        password = getpass.getpass("New password: ")
        if getpass.getpass("Again: ") != password:
            sys.exit("The two passwords do not match.")
    if len(password) < MIN_PASSWORD_LENGTH:
        sys.exit(f"Use at least {MIN_PASSWORD_LENGTH} characters.")
    return password


def init_user(args) -> None:
    db, settings = _open()
    with db:
        if db.scalar(select(func.count()).select_from(User)):
            sys.exit("A user already exists. Use set-password to change the password.")
        db.add(User(username=args.username.strip().lower(), password_hash=hash_password(_ask_password(settings))))
        db.commit()
    print(f"User '{args.username.strip().lower()}' created.")


def set_password(args) -> None:
    db, settings = _open()
    with db:
        user = db.scalar(select(User))
        if user is None:
            sys.exit("No user yet. Run init-user first.")
        user.password_hash = hash_password(_ask_password(settings))
        user.failed_logins = 0
        user.locked_until = None
        db.execute(delete(SessionRow))
        db.commit()
    print("Password changed. Every device has been logged out.")


def seed_demo_data(db: Session, day: date) -> None:
    """Sample projects, crew and payments around `day`, so every screen has something on it."""
    cat = {c.name: c.id for c in db.scalars(select(Category))}

    workers = [
        Worker(name="Marco Silva", phone="555-0141", day_rate_cents=24000),
        Worker(name="Devon Clarke", phone="555-0178", day_rate_cents=22000),
        Worker(name="Sam Ortiz", phone="555-0113", day_rate_cents=20000),
        Worker(name="Luis Mendez", phone="555-0166", day_rate_cents=18000),
    ]
    lumber = Supplier(name="Northside Lumber", phone="555-0100")
    hardware = Supplier(name="Hardware Depot")
    concrete = Supplier(name="Ready Concrete", phone="555-0122")
    db.add_all([*workers, lumber, hardware, concrete])

    def ago(days: int) -> date:
        return day - timedelta(days=days)

    birch = Project(section="fence", fence_type="single", name="14 Birch Lane",
                    customer_name="A. Thompson", customer_phone="555-0190",
                    price_cents=680000, started_on=ago(12))
    # Several houses: each has its own customer and price, and the project has no price of its own.
    grove = Project(section="fence", fence_type="multiple", name="Maple Grove",
                    started_on=ago(20),
                    note="Cedar privacy fence, 6 ft, along the rear lot lines.")
    grove.houses = [
        House(house_number="101", customer_name="R. Patel", customer_phone="555-0131", price_cents=600000),
        House(house_number="103", customer_name="S. Nguyen", customer_phone="555-0147", price_cents=640000),
        House(house_number="105", customer_name="M. Rossi", price_cents=580000),
        House(house_number="107", customer_name="K. Brown", customer_phone="555-0162", price_cents=580000),
    ]
    deck = Project(section="other", name="Miller deck", customer_name="J. Miller",
                   price_cents=1250000, started_on=ago(8))
    pergola = Project(section="other", name="Chen pergola", customer_name="L. Chen",
                      price_cents=420000, status="done", started_on=ago(40), finished_on=ago(26))
    db.add_all([birch, grove, deck, pergola])
    db.flush()

    def spend(project, days, category, cents, supplier=None, on_account=False, method="debit",
              description="", house=None):
        db.add(Expense(
            date=ago(days), project_id=project.id if project else None,
            house_id=house.id if house else None, category_id=cat[category],
            supplier_id=supplier.id if supplier else None, description=description,
            amount_cents=cents, pay_status="on_account" if on_account else "paid",
            method=None if on_account else method,
        ))

    spend(grove, 18, "Lumber", 486000, lumber, True, description="Cedar boards and 4x4 posts")
    spend(grove, 17, "Concrete", 115000, concrete, True, description="Post mix, 2 pallets")
    spend(grove, 15, "Hardware", 61240, hardware, description="Screws, brackets, post caps")
    spend(grove, 9, "Lumber", 38000, lumber, True, description="Extra gate frame", house=grove.houses[1])
    spend(grove, 6, "Lumber", -21500, lumber, True, description="Returned unused boards")
    spend(birch, 11, "Lumber", 142055, lumber, True, description="Pressure treated 2x4 and pickets")
    spend(birch, 10, "Hardware", 16420, hardware, description="Hinges, latch, screws")
    spend(birch, 12, "Permits", 9500, method="etransfer", description="Fence permit")
    spend(deck, 7, "Lumber", 327500, lumber, True, description="Joists and deck boards")
    spend(deck, 5, "Equipment rental", 21000, method="cash", description="Post hole auger, 1 day")
    spend(deck, 2, "Stain and paint", 28990, hardware, method="credit", description="Deck stain, 4 gal")
    spend(pergola, 38, "Lumber", 118000, lumber, description="6x6 posts and rafters")
    spend(pergola, 36, "Hardware", 14000, hardware, description="Lag bolts and anchors")
    spend(None, 3, "Fuel", 12648, description="Truck fuel")
    spend(None, 14, "Tools", 34900, hardware, method="credit", description="Impact driver")
    spend(None, 21, "Insurance", 42000, method="etransfer", description="Liability, monthly")

    marco, devon, sam, luis = workers
    this_monday = monday_of(day)
    last_monday = this_monday - timedelta(days=7)

    def work(worker, project, on, half_days=2):
        entry = plan_day(db, worker, project.id if project else None, on)
        if on < day:
            set_day(db, entry, "worked", half_days)
        elif half_days == 1:
            set_day(db, entry, "planned", 1)

    for offset in range(5):  # last week, Monday to Friday
        on = last_monday + timedelta(days=offset)
        work(marco, grove, on)
        work(devon, grove, on)
        work(sam, birch, on, half_days=1 if offset == 3 else 2)
        if offset >= 2:
            work(luis, deck, on)
    for offset in range(5):  # this week
        on = this_monday + timedelta(days=offset)
        work(marco, grove, on)
        work(devon, deck if offset >= 3 else grove, on)
        work(sam, birch, on)
        work(luis, deck, on)
    for offset in (34, 33, 32):  # the finished pergola
        on = ago(offset)
        if on.weekday() < 5:
            work(marco, pergola, on)

    db.add_all([
        CustomerPayment(project_id=grove.id, house_id=grove.houses[0].id, date=ago(19), amount_cents=200000, method="cheque", note="Deposit"),
        CustomerPayment(project_id=grove.id, house_id=grove.houses[1].id, date=ago(18), amount_cents=200000, method="etransfer", note="Deposit"),
        CustomerPayment(project_id=grove.id, house_id=grove.houses[1].id, date=ago(6), amount_cents=200000, method="etransfer", note="Second instalment"),
        CustomerPayment(project_id=grove.id, house_id=grove.houses[3].id, date=ago(12), amount_cents=200000, method="cash", note="Deposit, paid on site"),
        CustomerPayment(project_id=birch.id, date=ago(12), amount_cents=200000, method="etransfer", note="Deposit"),
        CustomerPayment(project_id=deck.id, date=ago(8), amount_cents=400000, method="etransfer", note="Deposit"),
        CustomerPayment(project_id=pergola.id, date=ago(25), amount_cents=420000, method="cheque", note="Paid in full"),
        WorkerPayment(worker_id=marco.id, date=ago(3), amount_cents=120000, method="etransfer"),
        WorkerPayment(worker_id=devon.id, date=ago(3), amount_cents=110000, method="etransfer"),
        WorkerPayment(worker_id=sam.id, date=ago(3), amount_cents=70000, method="cash"),
        SupplierPayment(supplier_id=lumber.id, date=ago(10), amount_cents=300000, method="cheque", note="On account"),
    ])


def seed_demo(args) -> None:
    db, settings = _open()
    with db:
        if db.scalar(select(func.count()).select_from(Project)):
            sys.exit("Demo data is only added to an empty database.")
        seed_demo_data(db, today(settings.timezone))
        db.commit()
    print("Demo data added.")


def clear_entries(args) -> None:
    """Before handover: empty the system of everything entered, keeping how it is set up."""
    from .services import handover

    settings = get_settings()
    if not settings.db_path.exists():
        sys.exit(f"There is no database at {settings.db_path}.")
    labels = {
        "projects": "projects", "expenses": "expenses", "work_days": "work days", "workers": "workers",
        "suppliers": "suppliers", "customer_payments": "payments from customers",
        "worker_payments": "payments to workers", "supplier_payments": "payments to suppliers", "quotes": "quotes",
        "invoices": "invoices", "bank_entries": "Banking deposits, withdrawals and moves",
    }
    print("This clears everything that was ENTERED:")
    for table, count in handover.entry_counts(settings.data_dir).items():
        print(f"  {count:>6}  {labels[table]}")
    print("  and the login, the record of changes and the backup password.")
    print("It KEEPS how the system is set up: the business name, expense categories,")
    print("everything under Settings > Quotes and invoices, and the logo.")
    print("The next quote number, the next invoice number, the day Banking counts from and what")
    print("was owed on the credit card that day are kept as they are: set them in Settings")
    print("afterwards if they should be different.")
    print("The old database is moved into a folder beside it, not deleted.")
    if not args.yes:
        if input("\nType CLEAR to go ahead: ").strip() != "CLEAR":
            sys.exit("Nothing was changed.")
    result = handover.clear_entries(settings.data_dir)
    kept = result["kept"]
    print("\nDone. The system is empty and keeps its set-up:")
    print(f"  {kept.get('categories', 0)} expense categories, {kept.get('quote_categories', 0)} quote categories "
          f"with {kept.get('quote_template_items', 0)} items, {kept.get('settings', 0)} settings"
          f"{', and the logo' if result['logo_kept'] else ''}.")
    print(f"What was there before is in: {result['aside']}")
    print("There is no login now. Create one with: init-user")


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description="Ridge Finance setup commands")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("clear-entries", help="before handover: clear what was entered, keep the set-up")
    p.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    p.set_defaults(func=clear_entries)
    p = sub.add_parser("init-user", help="create the owner login")
    p.add_argument("--username", default="owner")
    p.set_defaults(func=init_user)
    sub.add_parser("set-password", help="reset the password").set_defaults(func=set_password)
    sub.add_parser("seed-demo", help="add sample data to an empty database").set_defaults(func=seed_demo)
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
