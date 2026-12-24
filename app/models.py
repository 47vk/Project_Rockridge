"""Database tables.

Every table is a SQLite STRICT table, so column types here must compile to
INTEGER or TEXT. Dates, timestamps and booleans use the small custom types below.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timezone

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import TypeDecorator

from . import methods
from .util import utcnow


class ISODate(TypeDecorator):
    """A date stored as 'YYYY-MM-DD' text, which sorts and compares correctly."""

    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None or isinstance(value, str):
            return value
        return value.isoformat()

    def process_result_value(self, value, dialect):
        return date.fromisoformat(value) if value else None


class UTCDateTime(TypeDecorator):
    """A UTC timestamp stored as 'YYYY-MM-DDTHH:MM:SSZ' text."""

    impl = Text
    cache_ok = True
    FMT = "%Y-%m-%dT%H:%M:%SZ"

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).strftime(self.FMT)

    def process_result_value(self, value, dialect):
        if not value:
            return None
        return datetime.strptime(value, self.FMT).replace(tzinfo=timezone.utc)


class IntBool(TypeDecorator):
    """A boolean stored as 0 or 1."""

    impl = Integer
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return None if value is None else int(bool(value))

    def process_result_value(self, value, dialect):
        return None if value is None else bool(value)


class Base(DeclarativeBase):
    pass


def rate_text(basis_points: int) -> str:
    """1300 -> '13', 1350 -> '13.5': a rate held in hundredths of a percent, as people write it."""
    whole, part = divmod(basis_points, 100)
    return str(whole) if part == 0 else f"{whole}.{part:02d}".rstrip("0")


def natural_key(text: str) -> list:
    """Sort key that reads numbers as numbers: '9' before '10', '12A' after '12'."""
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", text)]


STRICT = {"sqlite_strict": True}
METHOD_CHECK = methods.CHECK  # how a payment may be marked as paid: see methods.py


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    section: Mapped[str] = mapped_column(Text)  # fence | other
    fence_type: Mapped[str | None] = mapped_column(Text)  # single | multiple (fences only)
    name: Mapped[str] = mapped_column(Text)
    customer_name: Mapped[str] = mapped_column(Text, default="")
    customer_phone: Mapped[str] = mapped_column(Text, default="")
    price_cents: Mapped[int | None] = mapped_column(Integer)  # agreed price for the whole project
    status: Mapped[str] = mapped_column(Text, default="active")  # active | done
    started_on: Mapped[date | None] = mapped_column(ISODate)
    finished_on: Mapped[date | None] = mapped_column(ISODate)
    note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    houses: Mapped[list["House"]] = relationship(back_populates="project", order_by="House.id")

    __table_args__ = (
        CheckConstraint("section IN ('fence','other')", name="ck_projects_section"),
        CheckConstraint(
            "(section = 'fence' AND fence_type IN ('single','multiple'))"
            " OR (section = 'other' AND fence_type IS NULL)",
            name="ck_projects_fence_type",
        ),
        CheckConstraint("status IN ('active','done')", name="ck_projects_status"),
        CheckConstraint("price_cents IS NULL OR price_cents >= 0", name="ck_projects_price"),
        CheckConstraint("length(name) > 0", name="ck_projects_name"),
        STRICT,
    )

    @property
    def is_multiple(self) -> bool:
        return self.fence_type == "multiple"

    @property
    def houses_sorted(self) -> list["House"]:
        """Houses in house-number order: 9 before 10, 12A after 12."""
        return sorted(self.houses, key=lambda house: natural_key(house.house_number))

    @property
    def kind_label(self) -> str:
        if self.section == "other":
            return "Project"
        return "Multiple houses" if self.is_multiple else "Single house"


class House(Base):
    """One house in a multiple-house fence project. Each has its own customer and its own
    agreed price, and client payments are recorded against the house."""

    __tablename__ = "houses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"))
    house_number: Mapped[str] = mapped_column(Text)
    note: Mapped[str] = mapped_column(Text, default="")
    customer_name: Mapped[str] = mapped_column(Text, default="", server_default="")
    customer_phone: Mapped[str] = mapped_column(Text, default="", server_default="")
    price_cents: Mapped[int | None] = mapped_column(Integer)  # agreed price for this house

    project: Mapped[Project] = relationship(back_populates="houses")

    __table_args__ = (
        UniqueConstraint("project_id", "house_number", name="uq_houses_project_number"),
        CheckConstraint("length(house_number) > 0", name="ck_houses_number"),
        CheckConstraint("price_cents IS NULL OR price_cents >= 0", name="ck_houses_price"),
        STRICT,
    )


class Category(Base):
    __tablename__ = "categories"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(Text, unique=True)
    archived: Mapped[bool] = mapped_column(IntBool, default=False)

    __table_args__ = (CheckConstraint("length(name) > 0", name="ck_categories_name"), STRICT)


class Supplier(Base):
    __tablename__ = "suppliers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(Text, unique=True)
    phone: Mapped[str] = mapped_column(Text, default="")
    note: Mapped[str] = mapped_column(Text, default="")
    archived: Mapped[bool] = mapped_column(IntBool, default=False)

    __table_args__ = (CheckConstraint("length(name) > 0", name="ck_suppliers_name"), STRICT)


class Expense(Base):
    __tablename__ = "expenses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    date: Mapped[date] = mapped_column(ISODate)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id"))  # empty = general
    house_id: Mapped[int | None] = mapped_column(ForeignKey("houses.id"))  # empty = all houses
    category_id: Mapped[int] = mapped_column(ForeignKey("categories.id"))
    supplier_id: Mapped[int | None] = mapped_column(ForeignKey("suppliers.id"))
    description: Mapped[str] = mapped_column(Text, default="")
    amount_cents: Mapped[int] = mapped_column(Integer)  # negative = a return
    pay_status: Mapped[str] = mapped_column(Text, default="paid")  # paid | on_account
    method: Mapped[str | None] = mapped_column(Text)
    note: Mapped[str] = mapped_column(Text, default="")
    voided_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    void_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)

    project: Mapped[Project | None] = relationship()
    house: Mapped[House | None] = relationship()
    category: Mapped[Category] = relationship()
    supplier: Mapped[Supplier | None] = relationship()
    edits: Mapped[list["ExpenseEdit"]] = relationship(
        back_populates="expense", order_by="ExpenseEdit.id"
    )

    __table_args__ = (
        CheckConstraint("amount_cents <> 0", name="ck_expenses_amount"),
        CheckConstraint("pay_status IN ('paid','on_account')", name="ck_expenses_pay_status"),
        CheckConstraint(
            "pay_status = 'paid' OR supplier_id IS NOT NULL", name="ck_expenses_account_supplier"
        ),
        CheckConstraint(
            "house_id IS NULL OR project_id IS NOT NULL", name="ck_expenses_house_project"
        ),
        CheckConstraint(METHOD_CHECK, name="ck_expenses_method"),
        Index("ix_expenses_date", "date"),
        Index("ix_expenses_project", "project_id"),
        Index("ix_expenses_supplier", "supplier_id"),
        STRICT,
    )

    @property
    def is_void(self) -> bool:
        return self.voided_at is not None


class ExpenseEdit(Base):
    """One change to a saved expense's amount, date or way of paying, with the reason
    given. Only ever added to."""

    __tablename__ = "expense_edits"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    expense_id: Mapped[int] = mapped_column(ForeignKey("expenses.id"))
    at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    old_amount_cents: Mapped[int] = mapped_column(Integer)
    new_amount_cents: Mapped[int] = mapped_column(Integer)
    note: Mapped[str] = mapped_column(Text)  # why it was changed
    # The date, the way of paying and "paid now or on account" before and after. Each of
    # them decides which Banking balance the expense counts in, so a change to one is kept
    # here like a change of amount. Empty on a row saved before these were recorded.
    old_date: Mapped[date | None] = mapped_column(ISODate)
    new_date: Mapped[date | None] = mapped_column(ISODate)
    old_method: Mapped[str | None] = mapped_column(Text)
    new_method: Mapped[str | None] = mapped_column(Text)
    old_pay_status: Mapped[str | None] = mapped_column(Text)
    new_pay_status: Mapped[str | None] = mapped_column(Text)

    expense: Mapped[Expense] = relationship(back_populates="edits")

    __table_args__ = (
        CheckConstraint("length(note) > 0", name="ck_expense_edits_note"),
        Index("ix_expense_edits_expense", "expense_id"),
        STRICT,
    )


class SupplierPayment(Base):
    __tablename__ = "supplier_payments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"))
    date: Mapped[date] = mapped_column(ISODate)
    amount_cents: Mapped[int] = mapped_column(Integer)
    method: Mapped[str | None] = mapped_column(Text)
    note: Mapped[str] = mapped_column(Text, default="")
    voided_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    void_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    supplier: Mapped[Supplier] = relationship()
    edits: Mapped[list["SupplierPaymentEdit"]] = relationship(
        back_populates="payment", order_by="SupplierPaymentEdit.id"
    )

    __table_args__ = (
        CheckConstraint("amount_cents > 0", name="ck_supplier_payments_amount"),
        CheckConstraint(METHOD_CHECK, name="ck_supplier_payments_method"),
        Index("ix_supplier_payments_supplier", "supplier_id"),
        STRICT,
    )


class CustomerPayment(Base):
    __tablename__ = "customer_payments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"))
    date: Mapped[date] = mapped_column(ISODate)
    amount_cents: Mapped[int] = mapped_column(Integer)
    method: Mapped[str | None] = mapped_column(Text)
    note: Mapped[str] = mapped_column(Text, default="")
    voided_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    void_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    # Which house paid, in a multiple-house project. Empty for every other project.
    house_id: Mapped[int | None] = mapped_column(ForeignKey("houses.id"))

    project: Mapped[Project] = relationship()
    house: Mapped[House | None] = relationship()
    edits: Mapped[list["CustomerPaymentEdit"]] = relationship(
        back_populates="payment", order_by="CustomerPaymentEdit.id"
    )

    __table_args__ = (
        CheckConstraint("amount_cents > 0", name="ck_customer_payments_amount"),
        CheckConstraint(METHOD_CHECK, name="ck_customer_payments_method"),
        Index("ix_customer_payments_project", "project_id"),
        Index("ix_customer_payments_house", "house_id"),
        STRICT,
    )


class PaymentEditMixin:
    """One change to a saved payment's amount, date or method, with the reason given.
    Rows are only ever added, so the history under a payment cannot be rewritten.
    Client, worker and supplier payments each keep theirs in a table of this shape."""

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    old_amount_cents: Mapped[int] = mapped_column(Integer)
    new_amount_cents: Mapped[int] = mapped_column(Integer)
    old_date: Mapped[date] = mapped_column(ISODate)
    new_date: Mapped[date] = mapped_column(ISODate)
    old_method: Mapped[str | None] = mapped_column(Text)
    new_method: Mapped[str | None] = mapped_column(Text)
    note: Mapped[str] = mapped_column(Text)  # why it was changed


def _edit_table_args(table: str) -> tuple:
    return (
        CheckConstraint("length(note) > 0", name=f"ck_{table}_note"),
        CheckConstraint("new_amount_cents > 0", name=f"ck_{table}_amount"),
        Index(f"ix_{table}_payment", "payment_id"),
        STRICT,
    )


class CustomerPaymentEdit(PaymentEditMixin, Base):
    __tablename__ = "customer_payment_edits"

    payment_id: Mapped[int] = mapped_column(ForeignKey("customer_payments.id"))
    payment: Mapped[CustomerPayment] = relationship(back_populates="edits")

    __table_args__ = _edit_table_args("customer_payment_edits")


class SupplierPaymentEdit(PaymentEditMixin, Base):
    __tablename__ = "supplier_payment_edits"

    payment_id: Mapped[int] = mapped_column(ForeignKey("supplier_payments.id"))
    payment: Mapped[SupplierPayment] = relationship(back_populates="edits")

    __table_args__ = _edit_table_args("supplier_payment_edits")


class Worker(Base):
    __tablename__ = "workers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(Text, unique=True)
    phone: Mapped[str] = mapped_column(Text, default="")
    day_rate_cents: Mapped[int] = mapped_column(Integer)
    active: Mapped[bool] = mapped_column(IntBool, default=True)

    __table_args__ = (
        CheckConstraint("day_rate_cents >= 0", name="ck_workers_rate"),
        CheckConstraint("length(name) > 0", name="ck_workers_name"),
        STRICT,
    )


class WorkDay(Base):
    __tablename__ = "work_days"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    worker_id: Mapped[int] = mapped_column(ForeignKey("workers.id"))
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id"))  # empty = general
    date: Mapped[date] = mapped_column(ISODate)
    status: Mapped[str] = mapped_column(Text, default="planned")  # planned | worked | absent
    half_days: Mapped[int] = mapped_column(Integer, default=2)  # 2 = full day, 1 = half day
    rate_cents: Mapped[int | None] = mapped_column(Integer)  # stored when the day is confirmed
    pay_cents: Mapped[int | None] = mapped_column(Integer)
    note: Mapped[str] = mapped_column(Text, default="")

    worker: Mapped[Worker] = relationship()
    project: Mapped[Project | None] = relationship()

    __table_args__ = (
        CheckConstraint("status IN ('planned','worked','absent')", name="ck_work_days_status"),
        CheckConstraint("half_days IN (1, 2)", name="ck_work_days_half_days"),
        CheckConstraint(
            "(status = 'worked' AND rate_cents IS NOT NULL AND pay_cents IS NOT NULL)"
            " OR (status <> 'worked' AND rate_cents IS NULL AND pay_cents IS NULL)",
            name="ck_work_days_pay",
        ),
        Index("ix_work_days_date", "date"),
        Index("ix_work_days_worker", "worker_id", "date"),
        Index("ix_work_days_project", "project_id"),
        STRICT,
    )

    @property
    def day_label(self) -> str:
        return "Half day" if self.half_days == 1 else "Full day"


class WorkerPayment(Base):
    __tablename__ = "worker_payments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    worker_id: Mapped[int] = mapped_column(ForeignKey("workers.id"))
    date: Mapped[date] = mapped_column(ISODate)
    amount_cents: Mapped[int] = mapped_column(Integer)
    method: Mapped[str | None] = mapped_column(Text)
    note: Mapped[str] = mapped_column(Text, default="")
    voided_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    void_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    worker: Mapped[Worker] = relationship()
    edits: Mapped[list["WorkerPaymentEdit"]] = relationship(
        back_populates="payment", order_by="WorkerPaymentEdit.id"
    )

    __table_args__ = (
        CheckConstraint("amount_cents > 0", name="ck_worker_payments_amount"),
        CheckConstraint(METHOD_CHECK, name="ck_worker_payments_method"),
        Index("ix_worker_payments_worker", "worker_id"),
        STRICT,
    )


class WorkerPaymentEdit(PaymentEditMixin, Base):
    __tablename__ = "worker_payment_edits"

    payment_id: Mapped[int] = mapped_column(ForeignKey("worker_payments.id"))
    payment: Mapped[WorkerPayment] = relationship(back_populates="edits")

    __table_args__ = _edit_table_args("worker_payment_edits")


class PaymentDay(Base):
    """Money from one payment to a worker, put against one day that worker worked.

    This is what makes a day 'paid' on the worker's calendar. It says which days the
    money is FOR and nothing else: what a worker has earned, has been paid and is owed
    is still worked out from the days and the payments themselves, so these rows can
    never make a balance wrong. They go with their payment or their day (see
    services/paydays.py).
    """

    __tablename__ = "worker_payment_days"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    payment_id: Mapped[int] = mapped_column(ForeignKey("worker_payments.id", ondelete="CASCADE"))
    work_day_id: Mapped[int] = mapped_column(ForeignKey("work_days.id", ondelete="CASCADE"))
    amount_cents: Mapped[int] = mapped_column(Integer)

    payment: Mapped[WorkerPayment] = relationship()
    work_day: Mapped[WorkDay] = relationship()

    __table_args__ = (
        UniqueConstraint("payment_id", "work_day_id", name="uq_worker_payment_days"),
        CheckConstraint("amount_cents > 0", name="ck_worker_payment_days_amount"),
        Index("ix_worker_payment_days_day", "work_day_id"),
        STRICT,
    )


class BankEntry(Base):
    """Money put into or taken out of Cash or Digital by hand, or moved between them.

    Banking works its balances out from the payments and expenses entered everywhere
    else in the app; it keeps no copy of them. These rows are the only money entries
    that exist for Banking alone: money that is not a client payment, a payment to a
    worker or supplier, or an expense.

      kind 'in'    a deposit into `account`
      kind 'out'   a withdrawal from `account`
      kind 'move'  from `account` to `to_account`: cash taken to the bank, cash drawn
                   from it, or (to 'card') a credit card bill paid
    """

    __tablename__ = "bank_entries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    date: Mapped[date] = mapped_column(ISODate)
    kind: Mapped[str] = mapped_column(Text)  # in | out | move
    account: Mapped[str] = mapped_column(Text)  # cash | digital
    to_account: Mapped[str | None] = mapped_column(Text)  # only for a move: cash | digital | card
    amount_cents: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str] = mapped_column(Text, default="")  # why, for a deposit or withdrawal: see banking.REASONS
    method: Mapped[str | None] = mapped_column(Text)  # how, on the Digital side; empty for cash
    note: Mapped[str] = mapped_column(Text, default="")
    voided_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    void_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    edits: Mapped[list["BankEntryEdit"]] = relationship(
        back_populates="payment", order_by="BankEntryEdit.id"
    )

    __table_args__ = (
        CheckConstraint("amount_cents > 0", name="ck_bank_entries_amount"),
        CheckConstraint("kind IN ('in','out','move')", name="ck_bank_entries_kind"),
        CheckConstraint("account IN ('cash','digital')", name="ck_bank_entries_account"),
        # A move with an empty to_account makes this rule's answer unknown, which a CHECK
        # lets through. db.py closes that with a rule of its own (TRIGGERS).
        CheckConstraint(
            "(kind = 'move' AND to_account IN ('cash','digital','card') AND to_account <> account)"
            " OR (kind <> 'move' AND to_account IS NULL)",
            name="ck_bank_entries_move",
        ),
        CheckConstraint(METHOD_CHECK, name="ck_bank_entries_method"),
        Index("ix_bank_entries_date", "date"),
        STRICT,
    )


class BankEntryEdit(PaymentEditMixin, Base):
    """A change to a manual Banking entry, kept under it like a change to any payment."""

    __tablename__ = "bank_entry_edits"

    payment_id: Mapped[int] = mapped_column(ForeignKey("bank_entries.id"))
    payment: Mapped[BankEntry] = relationship(back_populates="edits")

    __table_args__ = _edit_table_args("bank_entry_edits")


class QuoteCategory(Base):
    """A selectable part of a quote, such as 'Pavilion' or 'Optional items'.

    kind 'items' brings a template of line items (description only; quantity and price
    are typed on each quote). kind 'amount' is a single figure, such as 'Permit'.
    """

    __tablename__ = "quote_categories"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(Text, unique=True)
    kind: Mapped[str] = mapped_column(Text, default="items")
    position: Mapped[int] = mapped_column(Integer, default=0)
    # The comments a quote starts with when this category is ticked, one per line.
    # Empty means the category has none of its own and the usual comments are used.
    comments: Mapped[str] = mapped_column(Text, default="", server_default="")

    items: Mapped[list["QuoteTemplateItem"]] = relationship(
        back_populates="category",
        order_by="QuoteTemplateItem.position, QuoteTemplateItem.id",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        CheckConstraint("kind IN ('items','amount')", name="ck_quote_categories_kind"),
        CheckConstraint("length(name) > 0", name="ck_quote_categories_name"),
        STRICT,
    )


class QuoteTemplateItem(Base):
    """One pre-written line of a category's template."""

    __tablename__ = "quote_template_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    category_id: Mapped[int] = mapped_column(ForeignKey("quote_categories.id"))
    description: Mapped[str] = mapped_column(Text)
    position: Mapped[int] = mapped_column(Integer, default=0)

    category: Mapped[QuoteCategory] = relationship(back_populates="items")

    __table_args__ = (
        CheckConstraint("length(description) > 0", name="ck_quote_template_items_description"),
        Index("ix_quote_template_items_category", "category_id"),
        STRICT,
    )


class _DocTotals:
    """How a quote and an invoice add themselves up. Both have sections and an optional HST rate."""

    @property
    def subtotal_cents(self) -> int:
        """Everything on it, before HST."""
        return sum(section.subtotal_cents for section in self.sections)

    @property
    def tax_cents(self) -> int:
        """HST on the subtotal, rounded half up to the cent. Zero when HST is not added."""
        if self.tax_rate_bp is None:
            return 0
        return (self.subtotal_cents * self.tax_rate_bp + 5000) // 10000

    @property
    def total_cents(self) -> int:
        """What the customer is asked for: the subtotal, plus HST when it is added."""
        return self.subtotal_cents + self.tax_cents

    @property
    def tax_rate_text(self) -> str:
        """'13' or '14.975': the rate without trailing zeros, for showing as a percentage."""
        if self.tax_rate_bp is None:
            return ""
        return rate_text(self.tax_rate_bp)


class _SectionTotals:
    @property
    def subtotal_cents(self) -> int:
        if self.kind == "amount":
            return self.amount_cents or 0
        return sum(line.total_cents for line in self.lines)


class _LineTotals:
    @property
    def total_cents(self) -> int:
        """Quantity times unit price, rounded half up to the cent."""
        return (self.qty_hundredths * self.unit_price_cents + 50) // 100

    @property
    def qty_text(self) -> str:
        """960, 12.5 or 0.25: no trailing zeros."""
        whole, part = divmod(self.qty_hundredths, 100)
        return str(whole) if part == 0 else f"{whole}.{part:02d}".rstrip("0")


class Quote(_DocTotals, Base):
    """A quotation. It keeps its own copy of every name and description, so editing the
    templates later never changes a quote that was already written."""

    __tablename__ = "quotes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    number: Mapped[str] = mapped_column(Text, unique=True)
    date: Mapped[date] = mapped_column(ISODate)
    address: Mapped[str] = mapped_column(Text)  # the bold line under the quote number
    city: Mapped[str] = mapped_column(Text, default="")
    comments: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)
    customer_name: Mapped[str] = mapped_column(Text, default="", server_default="")
    # 'sections': a project-total box, then a table for each part of the job.
    # 'simple': a "For" block with the customer's address, then one table and the total.
    layout: Mapped[str] = mapped_column(Text, default="sections", server_default="sections")
    # The HST rate added to this quote, in hundredths of a percent (1300 = 13%).
    # Empty means the quote excludes HST. Kept on the quote so a later change of
    # rate in Settings never alters a quote already written.
    tax_rate_bp: Mapped[int | None] = mapped_column(Integer)

    sections: Mapped[list["QuoteSection"]] = relationship(
        back_populates="quote",
        order_by="QuoteSection.position, QuoteSection.id",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        CheckConstraint("length(number) > 0", name="ck_quotes_number"),
        CheckConstraint("length(address) > 0", name="ck_quotes_address"),
        CheckConstraint("layout IN ('sections','simple')", name="ck_quotes_layout"),
        CheckConstraint(
            "tax_rate_bp IS NULL OR (tax_rate_bp >= 0 AND tax_rate_bp <= 10000)", name="ck_quotes_tax"
        ),
        Index("ix_quotes_date", "date"),
        STRICT,
    )


class QuoteSection(_SectionTotals, Base):
    __tablename__ = "quote_sections"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    quote_id: Mapped[int] = mapped_column(ForeignKey("quotes.id"))
    position: Mapped[int] = mapped_column(Integer, default=0)
    name: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text, default="items")
    amount_cents: Mapped[int | None] = mapped_column(Integer)  # only for kind 'amount'

    quote: Mapped[Quote] = relationship(back_populates="sections")
    lines: Mapped[list["QuoteLine"]] = relationship(
        back_populates="section",
        order_by="QuoteLine.position, QuoteLine.id",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        CheckConstraint("kind IN ('items','amount')", name="ck_quote_sections_kind"),
        CheckConstraint("amount_cents IS NULL OR amount_cents >= 0", name="ck_quote_sections_amount"),
        Index("ix_quote_sections_quote", "quote_id"),
        STRICT,
    )


class QuoteLine(_LineTotals, Base):
    __tablename__ = "quote_lines"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    section_id: Mapped[int] = mapped_column(ForeignKey("quote_sections.id"))
    position: Mapped[int] = mapped_column(Integer, default=0)
    description: Mapped[str] = mapped_column(Text)
    qty_hundredths: Mapped[int] = mapped_column(Integer)  # 960 is stored as 96000, 12.5 as 1250
    unit_price_cents: Mapped[int] = mapped_column(Integer)

    section: Mapped[QuoteSection] = relationship(back_populates="lines")

    __table_args__ = (
        CheckConstraint("qty_hundredths > 0", name="ck_quote_lines_qty"),
        CheckConstraint("unit_price_cents >= 0", name="ck_quote_lines_price"),
        CheckConstraint("length(description) > 0", name="ck_quote_lines_description"),
        Index("ix_quote_lines_section", "section_id"),
        STRICT,
    )


class Invoice(_DocTotals, Base):
    """An invoice: laid out like a quote, with a number series of its own.

    It is a document and nothing more. Saving, changing or deleting one changes no
    balance anywhere: what a client has paid is recorded on the project's Finance tab.
    The paid mark below is the owner's own note that an invoice has been settled.
    """

    __tablename__ = "invoices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    number: Mapped[str] = mapped_column(Text, unique=True)
    date: Mapped[date] = mapped_column(ISODate)
    address: Mapped[str] = mapped_column(Text)
    city: Mapped[str] = mapped_column(Text, default="")
    customer_name: Mapped[str] = mapped_column(Text, default="")
    layout: Mapped[str] = mapped_column(Text, default="simple")
    # The HST rate charged on this invoice, in hundredths of a percent. Empty means none.
    tax_rate_bp: Mapped[int | None] = mapped_column(Integer)
    note: Mapped[str] = mapped_column(Text, default="")  # printed under the total when filled in
    quote_number: Mapped[str] = mapped_column(Text, default="")  # the quote it was made from, if any
    paid_on: Mapped[date | None] = mapped_column(ISODate)  # empty: not marked paid
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)

    sections: Mapped[list["InvoiceSection"]] = relationship(
        back_populates="invoice",
        order_by="InvoiceSection.position, InvoiceSection.id",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        CheckConstraint("length(number) > 0", name="ck_invoices_number"),
        CheckConstraint("length(address) > 0", name="ck_invoices_address"),
        CheckConstraint("layout IN ('sections','simple')", name="ck_invoices_layout"),
        CheckConstraint(
            "tax_rate_bp IS NULL OR (tax_rate_bp >= 0 AND tax_rate_bp <= 10000)", name="ck_invoices_tax"
        ),
        Index("ix_invoices_date", "date"),
        STRICT,
    )

    @property
    def is_paid(self) -> bool:
        return self.paid_on is not None


class InvoiceSection(_SectionTotals, Base):
    __tablename__ = "invoice_sections"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    invoice_id: Mapped[int] = mapped_column(ForeignKey("invoices.id"))
    position: Mapped[int] = mapped_column(Integer, default=0)
    name: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text, default="items")
    amount_cents: Mapped[int | None] = mapped_column(Integer)  # only for kind 'amount'

    invoice: Mapped[Invoice] = relationship(back_populates="sections")
    lines: Mapped[list["InvoiceLine"]] = relationship(
        back_populates="section",
        order_by="InvoiceLine.position, InvoiceLine.id",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        CheckConstraint("kind IN ('items','amount')", name="ck_invoice_sections_kind"),
        CheckConstraint("amount_cents IS NULL OR amount_cents >= 0", name="ck_invoice_sections_amount"),
        Index("ix_invoice_sections_invoice", "invoice_id"),
        STRICT,
    )


class InvoiceLine(_LineTotals, Base):
    __tablename__ = "invoice_lines"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    section_id: Mapped[int] = mapped_column(ForeignKey("invoice_sections.id"))
    position: Mapped[int] = mapped_column(Integer, default=0)
    description: Mapped[str] = mapped_column(Text)
    qty_hundredths: Mapped[int] = mapped_column(Integer)
    unit_price_cents: Mapped[int] = mapped_column(Integer)

    section: Mapped[InvoiceSection] = relationship(back_populates="lines")

    __table_args__ = (
        CheckConstraint("qty_hundredths > 0", name="ck_invoice_lines_qty"),
        CheckConstraint("unit_price_cents >= 0", name="ck_invoice_lines_price"),
        CheckConstraint("length(description) > 0", name="ck_invoice_lines_description"),
        Index("ix_invoice_lines_section", "section_id"),
        STRICT,
    )


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    action: Mapped[str] = mapped_column(Text)
    entity: Mapped[str] = mapped_column(Text)
    entity_id: Mapped[int | None] = mapped_column(Integer)
    before_json: Mapped[str | None] = mapped_column(Text)
    after_json: Mapped[str | None] = mapped_column(Text)
    device: Mapped[str] = mapped_column(Text, default="")
    ip: Mapped[str] = mapped_column(Text, default="")
    # Filled in when something is deleted, so the History page can still say what it
    # was after the entry, and the things it referred to, are gone.
    summary: Mapped[str] = mapped_column(Text, default="", server_default="")
    reason: Mapped[str] = mapped_column(Text, default="", server_default="")
    # What it was deleted along with, such as "Project Maple Grove". Empty when it
    # was deleted on its own.
    part_of: Mapped[str] = mapped_column(Text, default="", server_default="")

    # Looked up by entry whenever one is created or deleted (see db.py).
    __table_args__ = (Index("ix_audit_log_entity", "entity", "entity_id"), STRICT)


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[str] = mapped_column(Text)

    __table_args__ = (STRICT,)


class User(Base):
    __tablename__ = "user"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(Text, unique=True)
    password_hash: Mapped[str] = mapped_column(Text)
    failed_logins: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(UTCDateTime)

    __table_args__ = (STRICT,)


class SessionRow(Base):
    __tablename__ = "sessions"

    id_hash: Mapped[str] = mapped_column(Text, primary_key=True)  # SHA-256 of the cookie value
    csrf: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_seen: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    device: Mapped[str] = mapped_column(Text, default="")
    ip: Mapped[str] = mapped_column(Text, default="")
    user_agent: Mapped[str] = mapped_column(Text, default="")

    __table_args__ = (STRICT,)


class FormToken(Base):
    """One-time tokens carried by 'create' forms, so a retried submit saves once."""

    __tablename__ = "form_tokens"

    token: Mapped[str] = mapped_column(Text, primary_key=True)
    used_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    __table_args__ = (STRICT,)
