"""Invoices: written on the same form as a quote, from the same categories, then viewed
or downloaded as a PDF. One can be started from a quote, which fills it in.

An invoice is a document. Nothing here touches a balance: the Paid mark is a note on
the invoice, and what a client has paid is still recorded on the project's Finance tab.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from ..auth import current_session
from ..db import get_db, set_setting
from ..models import Invoice, InvoiceSection, Quote, QuoteSection
from ..money import format_cents
from ..services import deleting, quote_preview
from ..services import invoices as svc
from ..services import quotes
from ..services.audit import audit, snapshot
from ..util import parse_date
from ..web import form_dict, redirect, render, today_for
from .quotes import TEMPLATES_URL, pdf_bytes

router = APIRouter(dependencies=[Depends(current_session)])

SHOW = {"all": "All", "unpaid": "Unpaid", "paid": "Paid"}


def _load(db: Session, invoice_id: int) -> Invoice:
    invoice = db.scalar(
        select(Invoice)
        .where(Invoice.id == invoice_id)
        .options(selectinload(Invoice.sections).selectinload(InvoiceSection.lines))
    )
    if invoice is None:
        raise HTTPException(status_code=404)
    return invoice


def _day(value) -> str:
    return f"{value:%b} {value.day}, {value.year}"


@router.get("/invoices")
def invoice_list(request: Request, db: Session = Depends(get_db)):
    """Every invoice, newest first. `q` finds invoices by number, address, city or
    customer; `show` keeps only the unpaid or only the paid ones."""
    search = request.query_params.get("q", "").strip()[:80]
    show = request.query_params.get("show", "all")
    show = show if show in SHOW else "all"
    query = select(Invoice).options(selectinload(Invoice.sections).selectinload(InvoiceSection.lines))
    if search:
        like = f"%{search.lstrip('#')}%"
        query = query.where(
            or_(
                Invoice.number.ilike(like),
                Invoice.address.ilike(like),
                Invoice.city.ilike(like),
                Invoice.customer_name.ilike(like),
            )
        )
    if show == "unpaid":
        query = query.where(Invoice.paid_on.is_(None))
    elif show == "paid":
        query = query.where(Invoice.paid_on.is_not(None))
    found = db.scalars(query.order_by(Invoice.date.desc(), Invoice.id.desc()).limit(500)).all()
    unpaid_count, unpaid_cents = svc.unpaid(db)
    return render(
        request,
        "invoices_list.html",
        nav="invoices",
        title="Invoices",
        invoices=found,
        search=search,
        show=show,
        shows=SHOW,
        total_count=db.scalar(select(func.count()).select_from(Invoice)),
        unpaid_count=unpaid_count,
        unpaid_cents=unpaid_cents,
    )


def _form(request: Request, db: Session, *, invoice: Invoice | None, head: dict, f: dict | None,
          errors: list[str], source: Quote | None = None, status_code: int = 200):
    """The invoice form. `source` is the quote a new invoice is being made from: its
    sections and rows fill the form, and nothing is saved until Save is pressed."""
    return render(
        request,
        "quote_form.html",
        status_code=status_code,
        nav="invoices",
        title="Edit invoice" if invoice else "New invoice",
        word="invoice",
        base="/invoices",
        doc=invoice,
        head=head,
        blocks=quotes.form_sections(db, invoice or source, f),
        cities=quotes.past_cities(db),
        errors=errors,
        note="Total",
        layouts=quotes.LAYOUTS,
        hst_number=svc.settings(db)["invoice_hst_number"],
        # An invoice that already has HST keeps showing its own rate, not today's.
        tax_bp=invoice.tax_rate_bp if invoice is not None and invoice.tax_rate_bp is not None
        else quotes.tax_rate_bp(db),
    )


@router.get("/invoices/new")
def invoice_new(request: Request, db: Session = Depends(get_db)):
    """A blank invoice, or with ?quote=<id> one filled in from that quote."""
    today = today_for(request)
    source = None
    wanted = request.query_params.get("quote", "")
    if wanted.isdigit():
        source = db.scalar(
            select(Quote)
            .where(Quote.id == int(wanted))
            .options(selectinload(Quote.sections).selectinload(QuoteSection.lines))
        )
        if source is None:
            raise HTTPException(status_code=404)
    head = svc.head_from_quote(db, source, today) if source else svc.blank_head(db, today)
    return _form(request, db, invoice=None, head=head, f=None, errors=[], source=source)


@router.post("/invoices")
def invoice_create(request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)):
    head, sections, errors = svc.read_invoice_form(db, f)
    if errors:
        return _form(request, db, invoice=None, head=f, f=f, errors=errors, status_code=400)
    invoice = Invoice()
    svc.apply_invoice(invoice, head, sections)
    db.add(invoice)
    db.flush()
    quotes.remember_number(db, invoice.number, quotes.INVOICE)
    audit(db, request, "create", invoice)
    db.commit()
    return redirect(request, f"/invoices/{invoice.id}", f"Invoice #{invoice.number} saved.")


@router.get("/invoices/{invoice_id}")
def invoice_detail(invoice_id: int, request: Request, db: Session = Depends(get_db)):
    """The invoice as it prints: each page of its PDF shown as a picture."""
    invoice = _load(db, invoice_id)
    pages = 0
    if quote_preview.available():
        pages = quote_preview.page_count(pdf_bytes(request, db, invoice, invoice=True))
    return render(
        request,
        "invoice_detail.html",
        nav="invoices",
        title=f"Invoice #{invoice.number}",
        invoice=invoice,
        pages=pages,
        hst_number=svc.settings(db)["invoice_hst_number"],
    )


@router.get("/invoices/{invoice_id}/page/{number}.png")
def invoice_page(invoice_id: int, number: int, request: Request, db: Session = Depends(get_db)):
    """Page `number` (from 1) of the invoice's PDF, as a picture for the page above."""
    invoice = _load(db, invoice_id)
    picture = quote_preview.page_png(pdf_bytes(request, db, invoice, invoice=True), number - 1)
    if picture is None:
        raise HTTPException(status_code=404)
    return Response(content=picture, media_type="image/png")


@router.get("/invoices/{invoice_id}/edit")
def invoice_edit_form(invoice_id: int, request: Request, db: Session = Depends(get_db)):
    invoice = _load(db, invoice_id)
    return _form(request, db, invoice=invoice, head=svc.saved_head(invoice), f=None, errors=[])


@router.post("/invoices/{invoice_id}")
def invoice_update(
    invoice_id: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    invoice = _load(db, invoice_id)
    head, sections, errors = svc.read_invoice_form(db, f, editing=invoice)
    if errors:
        return _form(request, db, invoice=invoice, head=f, f=f, errors=errors, status_code=400)
    before = snapshot(invoice) | {"total_cents": invoice.total_cents}
    svc.apply_invoice(invoice, head, sections)
    db.flush()
    quotes.remember_number(db, invoice.number, quotes.INVOICE)
    audit(db, request, "update", invoice, before=before)
    db.commit()
    return redirect(request, f"/invoices/{invoice.id}", f"Invoice #{invoice.number} updated.")


@router.post("/invoices/{invoice_id}/paid")
def invoice_paid(
    invoice_id: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    """Mark the invoice as paid. A mark only: it records no payment and changes no balance."""
    invoice = _load(db, invoice_id)
    back = f"/invoices/{invoice.id}#paid"
    try:
        day = parse_date(f.get("paid_on")) or today_for(request)
    except ValueError as exc:
        return redirect(request, back, str(exc), "error")
    if day > today_for(request):
        return redirect(request, back, "The day it was paid cannot be in the future.", "error")
    before = snapshot(invoice)
    invoice.paid_on = day
    audit(db, request, "update", invoice, before=before)
    db.commit()
    return redirect(
        request, back,
        f"Invoice #{invoice.number} marked as paid on {_day(day)}. This is a mark on the invoice only: "
        "the money itself is recorded on the project's Finance tab.",
    )


@router.post("/invoices/{invoice_id}/unpaid")
def invoice_unpaid(invoice_id: int, request: Request, db: Session = Depends(get_db)):
    invoice = _load(db, invoice_id)
    before = snapshot(invoice)
    invoice.paid_on = None
    audit(db, request, "update", invoice, before=before)
    db.commit()
    return redirect(request, f"/invoices/{invoice.id}#paid", f"Invoice #{invoice.number} marked as unpaid.")


@router.post("/invoices/{invoice_id}/delete")
def invoice_delete(
    invoice_id: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    """Delete an invoice. It may already have been sent to a client, so a reason is
    needed, and the history keeps its number, who it was for, its total and whether it
    was paid."""
    invoice = _load(db, invoice_id)
    reason = f.get("reason", "")[:300]
    if not reason:
        return redirect(request, f"/invoices/{invoice.id}#remove", deleting.REASON_NEEDED, "error")
    number, total = invoice.number, invoice.total_cents
    deleting.delete_entry(db, request, invoice, reason)
    db.commit()
    return redirect(
        request, "/invoices",
        f"Invoice #{number} ({format_cents(total)}) deleted. It is listed in the history.",
    )


@router.get("/invoices/{invoice_id}/pdf")
def invoice_pdf(invoice_id: int, request: Request, db: Session = Depends(get_db)):
    """The invoice as a PDF: shown in the browser, or downloaded with ?download=1."""
    invoice = _load(db, invoice_id)
    data = pdf_bytes(request, db, invoice, invoice=True)
    how = "attachment" if request.query_params.get("download") else "inline"
    return Response(
        content=data,
        media_type="application/pdf",
        headers={"Content-Disposition": f'{how}; filename="{quotes.file_name(invoice, "Invoice")}"'},
    )


# ---------- Settings > Quotes and invoices: what only an invoice has ----------

@router.post(TEMPLATES_URL + "/invoices")
def invoice_settings_save(request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)):
    """The HST/GST number, the next invoice number and the usual note. Set once, and
    used on every invoice until changed here."""
    set_setting(db, "invoice_hst_number", f.get("invoice_hst_number", "")[:40])
    set_setting(db, "invoice_next_number", f.get("invoice_next_number", "")[:30])
    set_setting(db, "invoice_note", f.get("invoice_note", "")[:svc.MAX_NOTE])
    audit(db, request, "update", entity="settings")
    db.commit()
    return redirect(request, TEMPLATES_URL + "#invoices", "Invoice details saved. Every invoice uses them from now on.")
