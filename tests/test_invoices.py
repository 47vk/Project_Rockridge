"""Invoices: written on the quote form, numbered in a series of their own, printed like
the business's own invoice, and marked paid without touching any balance."""
from __future__ import annotations

import io
from datetime import timedelta

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.cli import seed_demo_data
from app.db import get_setting
from app.models import AuditLog, CustomerPayment, Invoice, Quote
from app.services import invoices as svc
from app.services.totals import project_totals, supplier_balances, worker_balances
from app.util import today

from .test_quotes import FENCE, REFERENCE, quote_form

TODAY = today("America/Toronto")


def count(db, model) -> int:
    return db.scalar(select(func.count()).select_from(model))


def invoice_form(db, picks: dict, **head) -> dict:
    """The invoice form as the browser would send it: the quote form without comments."""
    data = quote_form(db, picks, **{
        "number": "1001", "address": "12 Example Street", "city": "Barrie, Ontario",
        "layout": "simple", "add_tax": "1", **head,
    })
    data.pop("comments", None)
    return {key: value for key, value in data.items() if value is not None}


def form_from(doc, **head) -> dict:
    """The form filled in from a saved quote or invoice, as its edit page sends it."""
    data = {"number": doc.number, "date": TODAY.isoformat(), "address": doc.address, "city": doc.city,
            "customer_name": doc.customer_name, "layout": doc.layout, **head}
    keys = []
    for section in doc.sections:
        key = f"s{section.id}"
        keys.append(key)
        data[f"name_{key}"], data[f"kind_{key}"], data[f"sel_{key}"] = section.name, section.kind, "1"
        if section.kind == "amount":
            data[f"amount_{key}"] = f"{(section.amount_cents or 0) / 100:.2f}"
        for n, line in enumerate(section.lines):
            data[f"desc_{key}_{n}"] = line.description
            data[f"qty_{key}_{n}"] = line.qty_text
            data[f"price_{key}_{n}"] = f"{line.unit_price_cents / 100:.2f}"
    data["keys"] = ",".join(keys)
    return {key: value for key, value in data.items() if value is not None}


def pdf_pages(owner, invoice) -> list[str]:
    pypdf = pytest.importorskip("pypdf")
    reader = pypdf.PdfReader(io.BytesIO(owner.get(f"/invoices/{invoice.id}/pdf").content))
    return [page.extract_text() for page in reader.pages]


def test_a_new_invoice_starts_like_the_business_invoice(owner, db):
    assert ">Invoices</a>" in owner.get("/").text                  # in the main menu
    assert "No invoices yet" in owner.get("/invoices").text

    page = owner.get("/invoices/new")
    assert page.status_code == 200 and "<h1>New invoice</h1>" in page.text
    # Its own number series, the single-table layout of the business's invoice, HST added.
    assert 'name="number" value="1001"' in page.text
    assert 'name="layout" value="simple" checked' in page.text
    assert "data-add-tax checked" in page.text and "Add HST (13%) to this invoice" in page.text
    # Who it is for starts empty, and so does the note. Nothing comes from the sample invoice.
    for field in ("address", "city", "customer_name"):
        assert f'name="{field}" value=""' in page.text
    assert '<textarea id="note" name="note" rows="3" maxlength="600"></textarea>' in page.text
    for sample in ("Milady", "80655", "744411356", "acknowledge"):
        assert sample not in page.text
    # An invoice has a note, not the comments page of a quote.
    assert 'name="comments"' not in page.text and "data-comments-box" not in page.text
    # No HST/GST number is set yet, and the form says so.
    assert "No HST/GST number is set" in page.text
    # The same categories and items as a quote.
    assert 'value="Double Door Gate"' in page.text and "<strong>Permit</strong>" in page.text


def test_an_invoice_adds_up_and_prints_like_the_sample(owner, db):
    page = owner.post("/invoices", invoice_form(db, FENCE, customer_name="Pat Sample"))
    invoice = db.scalar(select(Invoice))
    assert page.url.path == f"/invoices/{invoice.id}" and "Invoice #1001 saved" in page.text
    assert (invoice.layout, invoice.tax_rate_bp, invoice.paid_on, invoice.quote_number) == ("simple", 1300, None, "")
    assert (invoice.subtotal_cents, invoice.tax_cents, invoice.total_cents) == (564900, 73437, 638337)
    assert "$6,383.37" in page.text and "including HST 13%" in page.text and ">Unpaid<" in page.text

    shown = owner.get(f"/invoices/{invoice.id}/pdf")
    assert shown.headers["content-type"] == "application/pdf" and shown.content.startswith(b"%PDF")
    assert shown.headers["content-disposition"] == 'inline; filename="Invoice 1001 - 12 Example Street.pdf"'
    saved = owner.get(f"/invoices/{invoice.id}/pdf?download=1")
    assert saved.headers["content-disposition"].startswith("attachment;")

    pages = pdf_pages(owner, invoice)
    assert len(pages) == 1                      # no comments page
    first = pages[0]
    for expected in ("ROCKRIDGE BUILDERS LTD.", "GENERAL CONTRACTOR", "INVOICE #1001", TODAY.isoformat(), "FOR",
                     "Pat Sample", "12 Example Street", "Barrie, Ontario", "DESCRIPTION", "QTY", "UNIT PRICE",
                     "YOUR COST", "Double Door Gate", "$2,562.00", "SUBTOTAL", "$5,649.00", "SALES TAX", "13%",
                     "$734.37", "TOTAL", "$6,383.37", "(647) 801-8027", "THANK YOU"):
        assert expected in first, expected
    # Not a quote, no acknowledgement that it was paid, and no HST/GST line until one is set.
    for absent in ("QUOTE", "Comments", "acknowledge", "received", "HST/GST", "Excludes HST", "PROJECT TOTAL"):
        assert absent not in first, absent

    # The page shows the PDF as pictures, and the invoice is on the list.
    assert owner.get(f"/invoices/{invoice.id}/page/1.png").headers["content-type"] == "image/png"
    assert owner.get(f"/invoices/{invoice.id}/page/2.png").status_code == 404
    listing = owner.get("/invoices").text
    assert "#1001" in listing and "<b>Pat Sample</b>" in listing and "$6,383.37" in listing
    assert "<b>1</b> not marked paid, <b>$6,383.37</b> in all" in listing
    # Saving an invoice records no payment.
    assert count(db, CustomerPayment) == 0
    assert owner.get("/invoices/9999").status_code == 404 and owner.get("/invoices/9999/pdf").status_code == 404


def test_invoice_details_are_set_once_in_settings(owner, db):
    owner.post("/invoices", invoice_form(db, FENCE))
    early = db.scalar(select(Invoice))
    assert "HST/GST" not in pdf_pages(owner, early)[0]
    assert "No HST/GST number is set" in owner.get(f"/invoices/{early.id}").text

    saved = owner.post("/settings/quotes/invoices", {
        "invoice_hst_number": "123456789 RT0001", "invoice_next_number": "80656",
        "invoice_note": "Payment is due on receipt.\nE-transfer to pay@example.com",
    })
    assert "Invoice details saved" in saved.text and 'value="123456789 RT0001"' in saved.text
    assert "will be offered <b>#80656</b>" in saved.text
    assert "Invoice details" in owner.get("/settings").text

    # Every new invoice now starts with them.
    form = owner.get("/invoices/new").text
    assert 'name="number" value="80656"' in form and "HST/GST 123456789 RT0001" in form
    assert "Payment is due on receipt.\nE-transfer to pay@example.com</textarea>" in form
    assert "No HST/GST number is set" not in form

    owner.post("/invoices", invoice_form(
        db, FENCE, number="80656", note="Payment is due on receipt.\nE-transfer to pay@example.com"))
    invoice = db.scalar(select(Invoice).where(Invoice.number == "80656"))
    first = pdf_pages(owner, invoice)[0]
    for expected in ("INVOICE #80656", "HST/GST 123456789 RT0001", "Payment is due on receipt.",
                     "E-transfer to pay@example.com"):
        assert expected in first, expected
    # The number moved on by itself.
    assert get_setting(db, "invoice_next_number") == "80657"
    assert 'name="number" value="80657"' in owner.get("/invoices/new").text

    # The HST/GST number is a business detail: the earlier invoice prints it too, from now on.
    assert "HST/GST 123456789 RT0001" in pdf_pages(owner, early)[0]
    assert "No HST/GST number is set" not in owner.get(f"/invoices/{early.id}").text
    # The note belongs to each invoice: the earlier one has none, and this one's can be cleared.
    assert "Payment is due" not in pdf_pages(owner, early)[0]
    owner.post(f"/invoices/{invoice.id}", form_from(invoice, add_tax="1", note=""))
    assert "Payment is due" not in pdf_pages(owner, invoice)[0]

    # A quote carries no HST/GST number line.
    pypdf = pytest.importorskip("pypdf")
    owner.post("/quotes", quote_form(db, FENCE, number="7", layout="simple", add_tax="1"))
    quote = db.scalar(select(Quote))
    reader = pypdf.PdfReader(io.BytesIO(owner.get(f"/quotes/{quote.id}/pdf").content))
    assert "HST/GST" not in reader.pages[0].extract_text() and "QUOTE #7" in reader.pages[0].extract_text()


def test_invoice_numbers_are_their_own_series_and_never_reused(owner, db):
    # A quote and an invoice may share a number: the two series are separate.
    owner.post("/quotes", quote_form(db, FENCE, number="1001"))
    assert "Invoice #1001 saved" in owner.post("/invoices", invoice_form(db, FENCE, number="1001")).text
    assert count(db, Quote) == 1 and count(db, Invoice) == 1
    # Two invoices may not.
    clash = owner.post("/invoices", invoice_form(db, FENCE, number="1001"))
    assert clash.status_code == 400 and "Invoice #1001 already exists" in clash.text and count(db, Invoice) == 1

    assert 'name="number" value="1002"' in owner.get("/invoices/new").text
    owner.post("/invoices", invoice_form(db, FENCE, number="1002"))
    second = db.scalar(select(Invoice).where(Invoice.number == "1002"))
    owner.post(f"/invoices/{second.id}/delete", {"reason": "Written twice"})
    assert count(db, Invoice) == 1
    # 1002 was sent out once. It is not offered again.
    assert 'name="number" value="1003"' in owner.get("/invoices/new").text
    # Quotes still follow their own numbers.
    assert 'name="number" value="1002"' in owner.get("/quotes/new").text


def test_make_an_invoice_from_a_quote(owner, db):
    owner.post("/quotes", quote_form(db, REFERENCE, customer_name="Jordan Avery", add_tax="1"))
    quote = db.scalar(select(Quote))
    assert f'href="/invoices/new?quote={quote.id}"' in owner.get(f"/quotes/{quote.id}").text

    form = owner.get(f"/invoices/new?quote={quote.id}")
    assert form.status_code == 200 and "Filled in from quote #68029" in form.text
    # Who it is for, the layout and every row come from the quote; the number does not.
    for expected in ('name="number" value="1001"', 'name="quote_number" value="68029"',
                     'name="address" value="#1681 Vaughan Dr"', 'name="city" value="Caledon, Ontario"',
                     'name="customer_name" value="Jordan Avery"', 'name="layout" value="sections" checked',
                     'value="Piers/ Foundation brackets"', 'value="260.00"', 'value="960"', "data-add-tax checked"):
        assert expected in form.text, expected
    assert count(db, Invoice) == 0              # opening the form saves nothing

    page = owner.post("/invoices", form_from(quote, number="1001", add_tax="1", quote_number="68029"))
    invoice = db.scalar(select(Invoice))
    assert "Invoice #1001 saved" in page.text and "from quote #68029" in page.text
    assert (invoice.quote_number, invoice.layout, invoice.customer_name) == ("68029", "sections", "Jordan Avery")
    assert (invoice.subtotal_cents, invoice.total_cents) == (quote.subtotal_cents, quote.total_cents)
    assert "from quote #68029" in owner.get("/invoices").text
    # The quote is left exactly as it was.
    db.expire_all()
    assert count(db, Quote) == 1 and quote.total_cents == 2931220 and quote.number == "68029"

    # The project layout as an invoice: the project total box, headed INVOICE.
    first = pdf_pages(owner, invoice)[0]
    for expected in ("INVOICE #1001", "PROJECT TOTAL", "Jordan Avery", "Subtotal", "HST 13%", "Total, HST included", "$29,312.20"):
        assert expected in first, expected
    # Which quote it came from stays fixed when the invoice is edited, and HST can be taken off.
    owner.post(f"/invoices/{invoice.id}", form_from(invoice, quote_number="changed"))
    db.expire_all()
    assert invoice.quote_number == "68029" and invoice.tax_rate_bp is None
    first = pdf_pages(owner, invoice)[0]
    assert "$25,940.00" in first and "Excludes HST" not in first and "HST 13%" not in first

    assert owner.get("/invoices/new?quote=9999").status_code == 404


def test_the_paid_mark_changes_no_balance(owner, db):
    seed_demo_data(db, TODAY)
    db.commit()
    owner.post("/invoices", invoice_form(db, FENCE, customer_name="Pat Sample"))
    owner.post("/invoices", invoice_form(db, FENCE, number="1002", add_tax=None))
    first, second = db.scalars(select(Invoice).order_by(Invoice.number)).all()
    before = (project_totals(db), worker_balances(db), supplier_balances(db), count(db, CustomerPayment))
    assert "<b>2</b> not marked paid, <b>$12,032.37</b> in all" in owner.get("/invoices").text

    detail = owner.get(f"/invoices/{first.id}").text
    assert "Not marked as paid" in detail and f'action="/invoices/{first.id}/paid"' in detail
    assert "It records no payment" in detail            # the alert says what the mark is, and is not

    yesterday = TODAY - timedelta(days=1)
    marked = owner.post(f"/invoices/{first.id}/paid", {"paid_on": yesterday.isoformat()})
    db.expire_all()
    assert first.paid_on == yesterday and first.is_paid and "marked as paid" in marked.text
    assert "This is a mark on the invoice only" in marked.text and ">Paid<" in marked.text
    # A day that has not come yet is refused.
    late = owner.post(f"/invoices/{second.id}/paid", {"paid_on": (TODAY + timedelta(days=1)).isoformat()})
    db.expire_all()
    assert "cannot be in the future" in late.text and second.paid_on is None

    listing = owner.get("/invoices").text
    assert "<b>1</b> not marked paid, <b>$5,649.00</b> in all" in listing
    unpaid_only = owner.get("/invoices?show=unpaid").text
    assert "#1002" in unpaid_only and "#1001" not in unpaid_only
    paid_only = owner.get("/invoices?show=paid").text
    assert "#1001" in paid_only and "#1002" not in paid_only
    assert "#1001" in owner.get("/invoices?q=pat+sam").text and "#1002" not in owner.get("/invoices?q=pat+sam").text
    assert svc.unpaid(db) == (1, 564900)

    # The mark is only a mark: no payment was recorded and nobody's balance moved.
    assert (project_totals(db), worker_balances(db), supplier_balances(db), count(db, CustomerPayment)) == before
    # It is kept in the record of changes, and the printed invoice does not change.
    assert db.scalar(select(func.count()).select_from(AuditLog).where(
        AuditLog.entity == "invoices", AuditLog.action == "update")) == 1
    assert "PAID" not in pdf_pages(owner, first)[0].upper().replace("UNPAID", "")

    # Editing a paid invoice says so first, and keeps the mark.
    assert "marked as paid on" in owner.get(f"/invoices/{first.id}/edit").text
    owner.post(f"/invoices/{first.id}", form_from(first, add_tax="1", customer_name="Pat A. Sample"))
    db.expire_all()
    assert first.customer_name == "Pat A. Sample" and first.paid_on == yesterday

    # And it can be taken off again.
    undone = owner.post(f"/invoices/{first.id}/unpaid")
    db.expire_all()
    assert first.paid_on is None and "marked as unpaid" in undone.text
    assert "<b>2</b> not marked paid" in owner.get("/invoices").text
    assert (project_totals(db), worker_balances(db), supplier_balances(db), count(db, CustomerPayment)) == before


def test_deleting_an_invoice_needs_a_reason_and_leaves_a_history_line(owner, db):
    owner.post("/invoices", invoice_form(db, FENCE, customer_name="Pat Sample"))
    owner.post("/invoices", invoice_form(db, FENCE, number="1002"))
    invoice, other = db.scalars(select(Invoice).order_by(Invoice.number)).all()
    iid = invoice.id
    owner.post(f"/invoices/{iid}/paid", {"paid_on": TODAY.isoformat()})

    refused = owner.post(f"/invoices/{iid}/delete", {})
    assert "Say why it is being deleted" in refused.text and count(db, Invoice) == 2

    done = owner.post(f"/invoices/{iid}/delete", {"reason": "Sent to the wrong customer"})
    assert done.url.path == "/invoices" and "Invoice #1001 ($6,383.37) deleted" in done.text
    db.expire_all()
    assert db.get(Invoice, iid) is None and count(db, Invoice) == 1
    assert db.scalar(text("SELECT count(*) FROM invoice_lines")) == 6      # only the other invoice's rows are left

    line = db.scalars(select(AuditLog).where(AuditLog.action == "delete").order_by(AuditLog.id)).all()[-1]
    assert (line.entity, line.entity_id, line.reason) == ("invoices", iid, "Sent to the wrong customer")
    for part in ("Invoice #1001", "Pat Sample", "12 Example Street", "total $6,383.37", "marked paid"):
        assert part in line.summary, part
    history = owner.get("/history").text
    assert ">Invoice<" in history and "Sent to the wrong customer" in history and "Invoice #1001" in history

    # The database itself refuses to lose an invoice the history does not record.
    with pytest.raises(IntegrityError, match="only after the history records it"):
        db.execute(text("DELETE FROM invoices WHERE id = :id"), {"id": other.id})
    db.rollback()
    assert count(db, Invoice) == 1


def test_invoice_mistakes_are_explained_and_nothing_is_saved(owner, db):
    bad = invoice_form(db, {"Fence": [("Gate", "", "300"), ("Enclosing on left", "2", "abc")]}, number="", address="")
    page = owner.post("/invoices", bad)
    assert page.status_code == 400 and count(db, Invoice) == 0
    for message in ("Enter the invoice number.", "goes under the invoice number",
                    "has a price but no quantity", "Enclosing on left"):
        assert message in page.text, message
    nothing = owner.post("/invoices", invoice_form(db, {}))
    assert "Select at least one section for the invoice." in nothing.text and count(db, Invoice) == 0
    # What was typed comes back, so it can be fixed.
    assert 'value="abc"' in page.text and "<h1>New invoice</h1>" in page.text


def test_an_invoice_keeps_the_rate_it_was_saved_with(owner, db):
    owner.post("/invoices", invoice_form(db, FENCE))
    invoice = db.scalar(select(Invoice))
    owner.post("/settings/quotes/business", {"quote_company": "ROCKRIDGE BUILDERS LTD.", "quote_tax_rate": "15"})
    assert "Add HST (15%) to this invoice" in owner.get("/invoices/new").text
    assert "Add HST (13%) to this invoice" in owner.get(f"/invoices/{invoice.id}/edit").text
    owner.post(f"/invoices/{invoice.id}", form_from(invoice, add_tax="1"))
    db.expire_all()
    assert invoice.tax_rate_bp == 1300 and invoice.total_cents == 638337

    # Without HST an invoice shows the total alone: no tax line and no "excludes HST" note.
    owner.post(f"/invoices/{invoice.id}", form_from(invoice))
    db.expire_all()
    assert invoice.tax_rate_bp is None and invoice.total_cents == 564900
    first = pdf_pages(owner, invoice)[0]
    assert "TOTAL" in first and "$5,649.00" in first
    for absent in ("SALES TAX", "SUBTOTAL", "Excludes HST"):
        assert absent not in first, absent
    assert "no HST" in owner.get("/invoices").text


def test_addresses_on_invoices_are_offered_again(owner, db):
    owner.post("/invoices", invoice_form(db, FENCE, address="48 Lakeshore Road", city="Orillia", customer_name="Sam Rivers"))
    offered = owner.get("/quotes/addresses?q=lakesh").json()
    assert [(o["address"], o["city"], o["customer"]) for o in offered] == [("48 Lakeshore Road", "Orillia", "Sam Rivers")]
    assert offered[0]["note"].startswith("Invoice #1001")
    assert '<option value="Orillia">' in owner.get("/quotes/new").text


def test_invoices_need_login(anon):
    for url in ("/invoices", "/invoices/new", "/invoices/1", "/invoices/1/pdf", "/invoices/1/edit"):
        response = anon.get(url, follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == "/login", url
    for url in ("/invoices", "/invoices/1/paid", "/invoices/1/delete", "/settings/quotes/invoices"):
        assert anon.post(url, data={"reason": "x"}, follow_redirects=False).status_code in (303, 403), url
