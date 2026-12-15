"""Invoices: what only an invoice has.

The form, the categories and the adding up are shared with quotes (services/quotes.py),
and the PDF is drawn by the same code (services/quote_pdf.py).

AN INVOICE IS A DOCUMENT AND NOTHING MORE. Saving, changing, marking or deleting one
changes no balance anywhere in the system. What a client has paid is recorded on the
project's Finance tab, and only there. The Paid mark is the owner's own note that an
invoice has been settled: it records no payment.
"""
from __future__ import annotations

from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from ..db import get_setting
from ..models import Invoice, InvoiceSection, Quote
from . import quotes

# Set once under Settings > Quotes and invoices, and used on every invoice until changed.
# The company name, contact details, logo and HST rate are the ones quotes use.
SETTINGS = {
    "invoice_hst_number": "",  # printed as "HST/GST <number>" under the date; left off while empty
    "invoice_next_number": "",  # the number the next invoice is offered
    "invoice_note": "",  # the note a new invoice starts with, printed under its total
}
MAX_NOTE = 600


def settings(db: Session) -> dict[str, str]:
    return {key: get_setting(db, key, default) for key, default in SETTINGS.items()}


def details(db: Session) -> dict[str, str]:
    """Everything printed on an invoice that comes from Settings."""
    return quotes.business(db) | settings(db)


def blank_head(db: Session, today: date) -> dict[str, str]:
    """The top of a new invoice: today's date, the next invoice number, the single-table
    layout of the business's own invoice, HST added, and the usual note."""
    return {
        "number": quotes.next_number(db, quotes.INVOICE),
        "date": today.isoformat(),
        "address": "",
        "city": "",
        "customer_name": "",
        "layout": quotes.INVOICE.layout,
        "add_tax": "1",
        "note": get_setting(db, "invoice_note", ""),
        "quote_number": "",
    }


def head_from_quote(db: Session, quote: Quote, today: date) -> dict[str, str]:
    """A new invoice for the job a quote was written for: the quote's customer, address
    and layout, with today's date and a number from the invoice series."""
    head = blank_head(db, today)
    head.update(
        address=quote.address,
        city=quote.city,
        customer_name=quote.customer_name,
        layout=quote.layout,
        quote_number=quote.number,
    )
    return head


def saved_head(invoice: Invoice) -> dict[str, str]:
    """A saved invoice's own details, as the strings that fill the edit form."""
    return {
        "number": invoice.number,
        "date": invoice.date.isoformat(),
        "address": invoice.address,
        "city": invoice.city,
        "customer_name": invoice.customer_name,
        "layout": invoice.layout,
        "add_tax": "1" if invoice.tax_rate_bp is not None else "",
        "note": invoice.note,
        "quote_number": invoice.quote_number,
    }


def read_invoice_form(
    db: Session, f: dict[str, str], *, editing: Invoice | None = None
) -> tuple[dict, list[dict], list[str]]:
    """Validate the invoice form. Returns the invoice's own fields, its sections and a
    list of problems."""
    head, sections, errors = quotes.read_form(db, f, editing=editing, doc=quotes.INVOICE)
    head["note"] = f.get("note", "")[:MAX_NOTE].strip()
    # Which quote it was made from is fixed when the invoice is first saved.
    head["quote_number"] = editing.quote_number if editing is not None else f.get("quote_number", "")[:30]
    return head, sections, errors


def apply_invoice(invoice: Invoice, head: dict, sections: list[dict]) -> None:
    """Write the validated form onto the invoice, replacing its sections and lines."""
    quotes.apply_form(invoice, head, sections, quotes.INVOICE)
    invoice.note = head["note"]
    invoice.quote_number = head["quote_number"]


def unpaid(db: Session) -> tuple[int, int]:
    """How many invoices are not marked paid, and what they add up to."""
    rows = db.scalars(
        select(Invoice)
        .where(Invoice.paid_on.is_(None))
        .options(selectinload(Invoice.sections).selectinload(InvoiceSection.lines))
    ).all()
    return len(rows), sum(invoice.total_cents for invoice in rows)
