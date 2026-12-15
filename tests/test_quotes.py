"""Quotes: built from category templates, added up, and turned into a PDF."""
from __future__ import annotations

import html
import io
import re

import pytest
from sqlalchemy import func, select

from app.models import Project, Quote, QuoteCategory, QuoteLine, QuoteTemplateItem
from app.services import quotes as svc
from app.services.quotes import parse_qty
from app.util import today

TODAY = today("America/Toronto")


def count(db, model) -> int:
    return db.scalar(select(func.count()).select_from(model))


def quote_form(db, picks: dict, **head) -> dict:
    """The quote form as the browser would send it. `picks` maps a category name to its
    rows [(description, qty, price), ...], or to an amount for a one-amount category."""
    cats = svc.categories(db)
    data = {
        "keys": ",".join(f"c{c.id}" for c in cats),
        "number": "68029", "date": TODAY.isoformat(), "address": "#1681 Vaughan Dr",
        "city": "Caledon, Ontario", "comments": "1. Quote valid for 30 days.",
        **head,
    }
    for c in cats:
        key = f"c{c.id}"
        data[f"name_{key}"] = c.name
        data[f"kind_{key}"] = c.kind
        if c.name not in picks:
            continue
        data[f"sel_{key}"] = "1"
        if c.kind == "amount":
            data[f"amount_{key}"] = picks[c.name]
        else:
            for n, (description, qty, price) in enumerate(picks[c.name]):
                data[f"desc_{key}_{n}"] = description
                data[f"qty_{key}_{n}"] = qty
                data[f"price_{key}_{n}"] = price
    return data


def comments_box(page_text: str) -> str:
    """What the comments box on the quote form holds."""
    box = re.search(r'<textarea id="comments"[^>]*>(.*?)</textarea>', page_text, re.S)
    return html.unescape(box.group(1))


REFERENCE = {
    "Pavilion": [
        ("Piers/ Foundation brackets", "12", "260"),
        ("PVC Flooring ( per sqft)", "960", "20.00"),
        ("Spa area front glass encloser", "1", ""),         # no price: prints as $0.00
        ("Kitchen vaneer ( Flute panels)", "", ""),         # no quantity: left off the quote
    ],
    "Optional items": [("Post sconces", "4", "$280"), ("Swing daybed", "1", "2,500")],
    "Permit": "0",
}


def test_quantities():
    assert parse_qty("960") == 96000 and parse_qty("12.5") == 1250 and parse_qty(".25") == 25
    for bad in ("", "0", "abc", "1.234", "-2"):
        with pytest.raises(ValueError):
            parse_qty(bad)
    line = QuoteLine(description="x", qty_hundredths=1250, unit_price_cents=1001)
    assert line.total_cents == 12513 and line.qty_text == "12.5"   # 125.125 rounds half up
    assert QuoteLine(description="x", qty_hundredths=96000, unit_price_cents=1200).qty_text == "960"


def test_starting_templates_and_new_quote_form(owner, db):
    names = [c.name for c in svc.categories(db)]
    assert names == ["Deck & Roof", "Pavilion", "Fence", "Optional items", "Permit"]
    assert count(db, QuoteTemplateItem) == 23      # Pavilion 14, Fence 6, Optional items 3

    page = owner.get("/quotes/new")
    assert page.status_code == 200
    # Each category can be ticked, and brings its own descriptions with empty quantity and price.
    for name in names:
        assert f"<strong>{name.replace('&', '&amp;')}</strong>" in page.text
    assert 'value="Piers/ Foundation brackets"' in page.text and 'value="Swing daybed"' in page.text
    # The comments start from the usual ones: one validity period, not two.
    box = comments_box(page.text)
    assert "1. Quote valid for 30 days." in box and "4. Any changes are subject to additional fees." in box
    assert "seven days" not in box and len(box.splitlines()) == 6
    assert 'value="Double Door Gate"' in page.text   # the Fence template
    # The quote's own details start empty: no address, city or customer carried over from anywhere.
    for field in ("address", "city", "customer_name"):
        assert f'name="{field}" value=""' in page.text
    assert "Vaughan" not in page.text and "Caledon" not in page.text and "6802" not in page.text
    # It is given a number of its own straight away, HST is off, and the layout is the project one.
    assert 'name="number" value="1001"' in page.text
    assert 'name="add_tax" value="1" data-add-tax >' in page.text
    assert 'name="layout" value="sections" checked' in page.text
    assert owner.get("/quotes").status_code == 200


def test_quote_adds_itself_up(owner, db):
    page = owner.post("/quotes", quote_form(db, REFERENCE))
    quote = db.scalar(select(Quote))
    assert page.url.path == f"/quotes/{quote.id}" and "Quote #68029 saved" in page.text

    by_name = {s.name: s for s in quote.sections}
    assert list(by_name) == ["Pavilion", "Optional items", "Permit"]   # only what was ticked, in order
    pavilion = by_name["Pavilion"]
    assert [(l.description, l.qty_text, l.unit_price_cents, l.total_cents) for l in pavilion.lines] == [
        ("Piers/ Foundation brackets", "12", 26000, 312000),
        ("PVC Flooring ( per sqft)", "960", 2000, 1920000),
        ("Spa area front glass encloser", "1", 0, 0),
    ]
    assert pavilion.subtotal_cents == 2232000
    assert by_name["Optional items"].subtotal_cents == 112000 + 250000
    assert by_name["Permit"].subtotal_cents == 0
    assert quote.total_cents == 2232000 + 362000
    assert "$25,940.00" in page.text
    assert "#68029" in owner.get("/quotes").text

    # Every new quote is offered a number no other quote has: here, one past the highest used.
    assert 'name="number" value="68030"' in owner.get("/quotes/new").text

    # A next number set in Settings starts a series of the owner's own.
    details = {"quote_company": "ROCKRIDGE BUILDERS LTD.", "quote_next_number": "2001"}
    owner.post("/settings/quotes/business", details)
    assert 'name="number" value="2001"' in owner.get("/quotes/new").text
    owner.post("/quotes", quote_form(db, REFERENCE, number="2001"))
    assert 'name="number" value="2002"' in owner.get("/quotes/new").text
    # If that number gets used some other way, the next free one is offered instead.
    owner.post("/quotes", quote_form(db, REFERENCE, number="2002"))
    owner.post("/quotes", quote_form(db, REFERENCE, number="2003"))
    assert 'name="number" value="2004"' in owner.get("/quotes/new").text
    assert count(db, Quote) == 4 and len({q.number for q in db.scalars(select(Quote))}) == 4


def test_quote_mistakes_are_explained_and_nothing_is_saved(owner, db):
    cases = [
        ({}, "Select at least one section"),
        ({"Pavilion": [("Piers", "", "260")]}, "has a price but no quantity"),
        ({"Pavilion": [("Piers", "", "")]}, "has no rows with a quantity"),
        ({"Pavilion": [("Piers", "two", "260")]}, "not a valid quantity"),
        ({"Pavilion": [("Piers", "2", "lots")]}, "not a valid amount"),
        ({"Pavilion": [("", "2", "10")]}, "a quantity but no description"),
        ({"Permit": "free"}, "not a valid amount"),
    ]
    for picks, message in cases:
        page = owner.post("/quotes", quote_form(db, picks))
        assert page.status_code == 400 and message in page.text, message
    assert "Enter the quote number" in owner.post("/quotes", quote_form(db, REFERENCE, number="")).text
    assert "Enter the address" in owner.post("/quotes", quote_form(db, REFERENCE, address="")).text
    assert count(db, Quote) == 0

    # What was typed comes back, so it only needs correcting.
    page = owner.post("/quotes", quote_form(db, {"Pavilion": [("Custom arbour", "3", "oops")]}))
    assert 'value="Custom arbour"' in page.text and 'value="oops"' in page.text

    owner.post("/quotes", quote_form(db, REFERENCE))
    again = owner.post("/quotes", quote_form(db, REFERENCE))
    assert again.status_code == 400 and "Quote #68029 already exists" in again.text
    assert count(db, Quote) == 1


def test_pdf_view_and_download(owner, db):
    pypdf = pytest.importorskip("pypdf")
    owner.post("/quotes", quote_form(db, REFERENCE, comments="1. Quote valid for 30 days.\n2. Deposit on arrival of material."))
    quote = db.scalar(select(Quote))

    shown = owner.get(f"/quotes/{quote.id}/pdf")
    assert shown.status_code == 200 and shown.headers["content-type"] == "application/pdf"
    assert shown.headers["content-disposition"] == 'inline; filename="Quote 68029 - 1681 Vaughan Dr.pdf"'
    assert shown.content.startswith(b"%PDF")
    saved = owner.get(f"/quotes/{quote.id}/pdf?download=1")
    assert saved.headers["content-disposition"].startswith("attachment;")

    reader = pypdf.PdfReader(io.BytesIO(shown.content))
    assert len(reader.pages) == 2                      # the quote, then the comments
    first, second = (page.extract_text() for page in reader.pages)
    for text in ("ROCKRIDGE BUILDERS LTD.", "GENERAL CONTRACTOR", "QUOTE #68029", "#1681 Vaughan Dr",
                 "PROJECT TOTAL", "Pavilion", "Optional items", "Permit", "* Excludes HST", "$25,940.00",
                 "Piers/ Foundation brackets", "$3,120.00", "$19,200.00", "SUBTOTAL", "$22,320.00",
                 "(647) 801-8027", "THANK YOU"):
        assert text in first, text
    assert "Kitchen vaneer" not in first               # the row left without a quantity
    assert "Comments:" in second and "Deposit on arrival of material." in second
    assert (int(reader.pages[0].mediabox.width), int(reader.pages[0].mediabox.height)) == (612, 792)
    # A PDF is shown by the browser's own viewer; the web-page policies are not put on it.
    assert "content-security-policy" not in shown.headers and "x-frame-options" not in shown.headers
    assert shown.headers["x-content-type-options"] == "nosniff"

    assert owner.get("/quotes/9999/pdf").status_code == 404


def test_viewing_a_quote_needs_no_pdf_viewer(owner, db):
    """View shows the PDF's pages as pictures inside the app, so it opens in any browser."""
    owner.post("/quotes", quote_form(db, REFERENCE, comments="1. Quote valid for 30 days."))
    quote = db.scalar(select(Quote))
    page = owner.get(f"/quotes/{quote.id}")
    assert page.status_code == 200 and "Download PDF" in page.text and "$25,940.00" in page.text
    for number in (1, 2):                              # the quote, then the comments
        assert f'src="/quotes/{quote.id}/page/{number}.png' in page.text
        picture = owner.get(f"/quotes/{quote.id}/page/{number}.png")
        assert picture.status_code == 200 and picture.headers["content-type"] == "image/png"
        assert picture.content.startswith(b"\x89PNG") and len(picture.content) > 5000
    assert f"/quotes/{quote.id}/page/3.png" not in page.text
    for missing in (0, 3):
        assert owner.get(f"/quotes/{quote.id}/page/{missing}.png").status_code == 404
    assert owner.get("/quotes/9999/page/1.png").status_code == 404

    # The pictures follow the quote: dropping the comments drops the second page.
    data = quote_form(db, REFERENCE, comments="")
    data["keys"] = ",".join(f"s{s.id}" for s in quote.sections)
    for s in quote.sections:
        key = f"s{s.id}"
        data[f"name_{key}"], data[f"kind_{key}"], data[f"sel_{key}"] = s.name, s.kind, "1"
        data[f"amount_{key}"] = "0"
        for n, line in enumerate(s.lines):
            data[f"desc_{key}_{n}"], data[f"qty_{key}_{n}"], data[f"price_{key}_{n}"] = line.description, line.qty_text, "1"
    page = owner.post(f"/quotes/{quote.id}", data)
    assert f"/quotes/{quote.id}/page/1.png" in page.text and f"/quotes/{quote.id}/page/2.png" not in page.text
    assert owner.get(f"/quotes/{quote.id}/page/2.png").status_code == 404


def test_long_quote_runs_onto_more_pages(owner, db):
    pypdf = pytest.importorskip("pypdf")
    rows = [(f"Item number {n} with a fairly long description to print", "2", "10") for n in range(70)]
    owner.post("/quotes", quote_form(db, {"Pavilion": rows}, comments=""))
    quote = db.scalar(select(Quote))
    reader = pypdf.PdfReader(io.BytesIO(owner.get(f"/quotes/{quote.id}/pdf").content))
    assert len(reader.pages) >= 2                      # no comments page, so these are all table pages
    text = "".join(page.extract_text() for page in reader.pages)
    assert "Item number 0 " in text and "Item number 69 " in text and "Pavilion (continued)" in text
    assert "$1,400.00" in text and "Comments:" not in text


def test_edit_and_delete_a_quote(owner, db):
    owner.post("/quotes", quote_form(db, REFERENCE))
    quote = db.scalar(select(Quote))
    form = owner.get(f"/quotes/{quote.id}/edit")
    assert form.status_code == 200 and 'value="Post sconces"' in form.text and "Deck &amp; Roof" in form.text

    # Send the edit form back with the saved sections, changing one figure and dropping Optional items.
    data = {"number": "68029", "date": TODAY.isoformat(), "address": "#1681 Vaughan Dr", "city": "", "comments": ""}
    keys = []
    for s in quote.sections:
        key = f"s{s.id}"
        keys.append(key)
        data[f"name_{key}"], data[f"kind_{key}"] = s.name, s.kind
        if s.name == "Pavilion":
            data[f"sel_{key}"] = "1"
            data[f"desc_{key}_0"], data[f"qty_{key}_0"], data[f"price_{key}_0"] = "Piers/ Foundation brackets", "14", "260"
    data["keys"] = ",".join(keys)
    page = owner.post(f"/quotes/{quote.id}", data)
    db.expire_all()
    assert "Quote #68029 updated" in page.text
    assert [s.name for s in quote.sections] == ["Pavilion"] and quote.total_cents == 14 * 26000
    assert count(db, QuoteLine) == 1                   # the old lines are gone, not left behind

    quote_id = quote.id
    owner.post(f"/quotes/{quote_id}/delete")
    assert count(db, Quote) == 0 and count(db, QuoteLine) == 0
    assert owner.get(f"/quotes/{quote_id}").status_code == 404


def test_templates_are_edited_in_settings(owner, db):
    assert owner.get("/settings/quotes").status_code == 200
    assert "Open quote settings" in owner.get("/settings").text

    # A new category with its own items.
    owner.post("/settings/quotes/categories", {"name": "Gazebo", "kind": "items"})
    assert "already exists" in owner.post("/settings/quotes/categories", {"name": "gazebo", "kind": "items"}).text
    gazebo = db.scalar(select(QuoteCategory).where(QuoteCategory.name == "Gazebo"))
    for text in ("Concrete pad", "Cedar posts", "Shingle roof"):
        owner.post(f"/settings/quotes/categories/{gazebo.id}/items", {"description": text})
    items = lambda: [i.description for i in db.scalars(  # noqa: E731
        select(QuoteTemplateItem).where(QuoteTemplateItem.category_id == gazebo.id)
        .order_by(QuoteTemplateItem.position, QuoteTemplateItem.id))]
    assert items() == ["Concrete pad", "Cedar posts", "Shingle roof"]

    # Reword, reorder and delete items.
    by_text = {i.description: i for i in db.scalars(select(QuoteTemplateItem).where(QuoteTemplateItem.category_id == gazebo.id))}
    owner.post(f"/settings/quotes/items/{by_text['Cedar posts'].id}", {"action": "save", "description": "Cedar posts 6x6"})
    owner.post(f"/settings/quotes/items/{by_text['Shingle roof'].id}", {"action": "up", "description": "Shingle roof"})
    owner.post(f"/settings/quotes/items/{by_text['Concrete pad'].id}", {"action": "delete", "description": "Concrete pad"})
    assert items() == ["Shingle roof", "Cedar posts 6x6"]

    # Rename and move the category; the new quote form follows.
    owner.post(f"/settings/quotes/categories/{gazebo.id}", {"action": "rename", "name": "Gazebo & Pergola"})
    for _ in range(10):
        owner.post(f"/settings/quotes/categories/{gazebo.id}", {"action": "up", "name": "Gazebo & Pergola"})
    assert svc.categories(db)[0].name == "Gazebo & Pergola"
    form = owner.get("/quotes/new").text
    assert "Gazebo &amp; Pergola" in form and 'value="Cedar posts 6x6"' in form and "Concrete pad" not in form

    # A quote keeps its own copy: deleting the category later does not change it.
    owner.post("/quotes", quote_form(db, {"Gazebo & Pergola": [("Shingle roof", "1", "900")]}))
    gazebo_id = gazebo.id
    owner.post(f"/settings/quotes/categories/{gazebo_id}", {"action": "delete", "name": "x"})
    assert db.get(QuoteCategory, gazebo_id) is None
    assert count(db, QuoteTemplateItem) == 23          # its items went with it; the others are untouched
    quote = db.scalar(select(Quote))
    assert [s.name for s in quote.sections] == ["Gazebo & Pergola"] and quote.total_cents == 90000
    # It can still be edited, and offers the current categories to add.
    edit = owner.get(f"/quotes/{quote.id}/edit").text
    assert 'value="Shingle roof"' in edit and "<strong>Pavilion</strong>" in edit

    # A one-amount category has no items.
    permit = db.scalar(select(QuoteCategory).where(QuoteCategory.name == "Permit"))
    assert owner.post(f"/settings/quotes/categories/{permit.id}/items", {"description": "x"}).status_code == 404


def test_business_details_comments_and_logo(owner, db, app):
    from PIL import Image

    pypdf = pytest.importorskip("pypdf")
    owner.post("/settings/quotes/business", {
        "quote_company": "ROCKRIDGE BUILDERS LTD.", "quote_tagline": "DECKS AND FENCES",
        "quote_contact": "(555) 010-0000\nquotes@example.test", "quote_thanks": "THANKS",
        "quote_total_note": "* Plus HST", "quote_next_number": "Q-0100",
    })
    owner.post("/settings/quotes/comments", {"quote_comments": "1. Valid for 15 days.\n2. Half up front."})
    form = owner.get("/quotes/new").text
    assert 'name="number" value="Q-0100"' in form and "Valid for 15 days." in form and "* Plus HST" in form
    assert "Enter the company name" in owner.post("/settings/quotes/business", {"quote_next_number": "1"}).text

    # A logo: only a real PNG or JPEG is kept, and it is stored re-drawn as a PNG.
    def upload(content: bytes, name: str = "logo.png"):
        owner.db.rollback()
        return owner.client.post("/settings/quotes/logo", data={"csrf_token": owner.csrf},
                                 files={"logo": (name, content, "image/png")})

    assert "Upload a PNG or JPEG picture" in upload(b"<script>alert(1)</script>").text
    assert owner.get("/settings/quotes/logo").status_code == 404
    picture = io.BytesIO()
    Image.new("RGB", (300, 120), (217, 4, 41)).save(picture, format="JPEG")
    assert "Logo saved" in upload(picture.getvalue(), "logo.jpg").text
    stored = app.state.settings.data_dir / "uploads" / "quote-logo.png"
    assert stored.read_bytes().startswith(b"\x89PNG")
    assert owner.get("/settings/quotes/logo").headers["content-type"] == "image/png"

    owner.post("/quotes", quote_form(db, REFERENCE, number="Q-0100", comments="1. Valid for 15 days."))
    quote = db.scalar(select(Quote))
    pdf = owner.get(f"/quotes/{quote.id}/pdf")
    reader = pypdf.PdfReader(io.BytesIO(pdf.content))
    first = reader.pages[0].extract_text()
    for text in ("DECKS AND FENCES", "QUOTE #Q-0100", "* Plus HST", "quotes@example.test", "THANKS"):
        assert text in first, text
    assert len(reader.pages[0].images) == 1            # the logo is in the header

    owner.db.rollback()
    removed = owner.client.post("/settings/quotes/logo", data={"csrf_token": owner.csrf, "remove": "1"})
    assert "Logo removed" in removed.text and not stored.exists()
    assert owner.get(f"/quotes/{quote.id}/pdf").status_code == 200


FENCE = {
    "Fence": [
        ("6' Fully Privacy Fence on left side", "61", "42"),
        ("6' Fully Privacy Fence on right side", "61", "21"),
        ("Enclosing on left", "11", "42"),
        ("Enclosing on right", "7", "42"),
        ("Double Door Gate", "1", "750"),
        ("Gate", "1", "300"),
    ],
}


def pdf_text(owner, quote) -> str:
    pypdf = pytest.importorskip("pypdf")
    reader = pypdf.PdfReader(io.BytesIO(owner.get(f"/quotes/{quote.id}/pdf").content))
    return reader.pages[0].extract_text()


def test_fence_format_with_hst(owner, db):
    """The single-table layout: a 'For' block, one table headed 'Your cost', then HST and the total."""
    page = owner.post("/quotes", quote_form(
        db, FENCE, number="5465", address="#117 Maple street, Drayton.", city="Ontario, Canada.",
        customer_name="Pat Sample", layout="simple", add_tax="1", comments="",
    ))
    quote = db.scalar(select(Quote))
    assert (quote.layout, quote.tax_rate_bp, quote.customer_name) == ("simple", 1300, "Pat Sample")
    assert (quote.subtotal_cents, quote.tax_cents, quote.total_cents) == (564900, 73437, 638337)
    assert "$6,383.37" in page.text and "including HST 13%" in page.text

    text = pdf_text(owner, quote)
    for expected in ("QUOTE #5465", "FOR", "Pat Sample", "#117 Maple street, Drayton.", "Ontario, Canada.",
                     "DESCRIPTION", "QTY", "UNIT PRICE", "YOUR COST", "Double Door Gate",
                     "$2,562.00", "$1,281.00", "SUBTOTAL", "$5,649.00", "SALES TAX", "13%", "$734.37", "TOTAL", "$6,383.37"):
        assert expected in text, expected   # the tax is worked out in dollars, with its rate beside it
    # None of the project layout's parts, and the note about excluding HST does not apply.
    assert "PROJECT TOTAL" not in text and "Excludes HST" not in text

    # The edit form comes back with the same choices.
    form = owner.get(f"/quotes/{quote.id}/edit").text
    assert 'name="layout" value="simple" checked' in form and 'data-add-tax checked' in form
    assert 'name="customer_name" value="Pat Sample"' in form


def test_hst_is_a_choice_on_either_layout(owner, db):
    # The fence layout without HST: a total, with the note that it excludes HST.
    owner.post("/quotes", quote_form(db, FENCE, number="1", layout="simple", comments=""))
    plain = db.scalar(select(Quote).where(Quote.number == "1"))
    assert plain.tax_rate_bp is None and plain.total_cents == plain.subtotal_cents == 564900
    text = pdf_text(owner, plain)
    assert "TOTAL" in text and "$5,649.00" in text and "* Excludes HST" in text
    assert "SALES TAX" not in text and "SUBTOTAL" not in text

    # The project layout with HST: subtotal, HST, and a total that includes it.
    owner.post("/quotes", quote_form(db, REFERENCE, number="2", add_tax="1", comments=""))
    taxed = db.scalar(select(Quote).where(Quote.number == "2"))
    assert (taxed.layout, taxed.subtotal_cents, taxed.tax_cents) == ("sections", 2594000, 337220)
    text = pdf_text(owner, taxed)
    for expected in ("PROJECT TOTAL", "Subtotal", "$25,940.00", "HST 13%", "$3,372.20", "Total, HST included", "$29,312.20"):
        assert expected in text, expected
    assert "Excludes HST" not in text

    # The list shows which is which.
    listing = owner.get("/quotes").text
    assert "with HST 13%" in listing and "HST not included" in listing

    # A new rate in Settings applies to new quotes only: a saved quote keeps its own.
    owner.post("/settings/quotes/business", {"quote_company": "ROCKRIDGE BUILDERS LTD.", "quote_tax_rate": "15"})
    assert "not a valid percentage" in owner.post(
        "/settings/quotes/business", {"quote_company": "X", "quote_tax_rate": "lots"}).text
    assert "Add HST (15%)" in owner.get("/quotes/new").text
    owner.post("/quotes", quote_form(db, FENCE, number="3", add_tax="1", comments=""))
    assert db.scalar(select(Quote).where(Quote.number == "3")).tax_cents == 84735       # 15% of 5,649.00
    db.expire_all()
    assert taxed.tax_rate_bp == 1300
    assert "Add HST (13%)" in owner.get(f"/quotes/{taxed.id}/edit").text

    # Saving it again keeps 13%; unticking the box takes HST off altogether.
    again = {"number": "2", "date": TODAY.isoformat(), "address": "x", "comments": "", "add_tax": "1"}
    keys = []
    for s in taxed.sections:
        key = f"s{s.id}"
        keys.append(key)
        again[f"name_{key}"], again[f"kind_{key}"], again[f"sel_{key}"], again[f"amount_{key}"] = s.name, s.kind, "1", "0"
        for n, line in enumerate(s.lines):
            again[f"desc_{key}_{n}"], again[f"qty_{key}_{n}"], again[f"price_{key}_{n}"] = line.description, line.qty_text, "10"
    again["keys"] = ",".join(keys)
    owner.post(f"/quotes/{taxed.id}", again)
    db.expire_all()
    assert taxed.tax_rate_bp == 1300
    del again["add_tax"]
    owner.post(f"/quotes/{taxed.id}", again)
    db.expire_all()
    assert taxed.tax_rate_bp is None and taxed.total_cents == taxed.subtotal_cents


def test_quotes_can_be_found_again(owner, db):
    owner.post("/quotes", quote_form(db, FENCE, number="5465", address="#117 Maple street", city="Drayton", customer_name="Pat Sample"))
    owner.post("/quotes", quote_form(db, REFERENCE, number="68027", address="#4 Syrup Drive", city="Brampton"))
    for search, found, missing in (("5465", "#5465", "#68027"), ("#68027", "#68027", "#5465"), ("maple", "#5465", "#68027"),
                                   ("BRAMPTON", "#68027", "#5465"), ("pat sam", "#5465", "#68027")):
        page = owner.get("/quotes", params={"q": search}).text
        assert f">{found}</a>" in page and f">{missing}</a>" not in page, search
    assert "No quote matches" in owner.get("/quotes", params={"q": "nothing like this"}).text
    everything = owner.get("/quotes").text
    assert ">#5465</a>" in everything and ">#68027</a>" in everything


def test_fence_template_reaches_an_existing_database(db):
    """A database set up before the Fence template had items gets them once, and only if Fence is still empty."""
    from sqlalchemy import delete

    from app.db import set_setting

    fence = db.scalar(select(QuoteCategory).where(QuoteCategory.name == "Fence"))
    items = lambda: [i.description for i in db.scalars(  # noqa: E731
        select(QuoteTemplateItem).where(QuoteTemplateItem.category_id == fence.id).order_by(QuoteTemplateItem.position))]
    db.execute(delete(QuoteTemplateItem).where(QuoteTemplateItem.category_id == fence.id))
    set_setting(db, "quote_templates_seed", "1")
    db.commit()
    db.expire_all()
    svc.seed_quote_templates(db)
    db.commit()
    assert len(items()) == 6 and "Double Door Gate" in items()

    # Done once: if the owner later empties or rewrites Fence, it is left as they made it.
    db.execute(delete(QuoteTemplateItem).where(QuoteTemplateItem.category_id == fence.id))
    db.add(QuoteTemplateItem(category_id=fence.id, description="Chain link, per foot", position=0))
    db.commit()
    db.expire_all()
    svc.seed_quote_templates(db)
    db.commit()
    assert items() == ["Chain link, per foot"]

    # The same for Fence's own comments, added later still: filled in once where Fence
    # has none, and the items the owner wrote are not touched by it.
    fence.comments = ""
    set_setting(db, "quote_templates_seed", "2")
    db.commit()
    svc.seed_quote_templates(db)
    db.commit()
    db.expire_all()
    assert fence.comments == svc.STARTING_COMMENTS["Fence"] and items() == ["Chain link, per foot"]
    fence.comments = ""
    db.commit()
    svc.seed_quote_templates(db)
    db.commit()
    db.expire_all()
    assert fence.comments == ""


def test_comments_are_joined_and_numbered_again():
    usual = "1. Quote valid for 30 days.\r\n2. 50% deposit required.\n"
    fence = "1. Pressure treated wood.\n2. 50% deposit required.\n\n3) Valid for seven days."
    pavilion = "Appliances are not included.\n1. 50%  Deposit required.\n2. Permit by owner."
    # No ticked category with comments of its own: the usual ones.
    assert svc.combine_comments(usual, []) == "1. Quote valid for 30 days.\n2. 50% deposit required."
    assert svc.combine_comments(usual, ["", "  \n"]) == svc.combine_comments(usual, [])
    # One with its own: those, in place of the usual ones.
    assert svc.combine_comments(usual, ["", fence]) == (
        "1. Pressure treated wood.\n2. 50% deposit required.\n3. Valid for seven days.")
    # Several: one list after another, a shared comment once, numbered again from 1.
    assert svc.combine_comments(usual, [fence, pavilion]) == (
        "1. Pressure treated wood.\n2. 50% deposit required.\n3. Valid for seven days.\n"
        "Appliances are not included.\n4. Permit by owner.")
    # A measurement at the start of a comment is not mistaken for its number.
    assert svc.combine_comments("2.5 m posts\n6*6 Post\n50% deposit", []) == "2.5 m posts\n6*6 Post\n50% deposit"
    assert svc.same_comments("1. A\r\n\r\n2. B ", "1. A\n2. B") and not svc.same_comments("1. A", "1. B")


def test_each_category_has_its_own_comments(owner, db):
    usual = svc.usual_comments(db)
    fence = db.scalar(select(QuoteCategory).where(QuoteCategory.name == "Fence"))
    pavilion = db.scalar(select(QuoteCategory).where(QuoteCategory.name == "Pavilion"))
    fence_own = svc.STARTING_COMMENTS["Fence"]
    assert fence.comments == fence_own and len(fence_own.splitlines()) == 11 and pavilion.comments == ""

    # Settings shows which categories have their own, and saves a change.
    settings = owner.get("/settings/quotes").text
    assert "11 of its own" in settings and "uses the usual comments" in settings
    saved = owner.post(f"/settings/quotes/categories/{pavilion.id}/comments",
                       {"comments": "1. Appliances are not included.\n2. 50% deposit required on the arrival of "
                                    "material and remaining upon completion of work."})
    assert "Comments for Pavilion saved" in saved.text
    db.expire_all()
    assert pavilion.comments.startswith("1. Appliances are not included.")

    # The new quote form: the box starts with the usual comments and is marked as still
    # following the ticks; each block carries its category's comments for the page to use.
    form = owner.get("/quotes/new").text
    assert comments_box(form) == usual and "data-comments-follow" in form
    assert 'data-comments="1. Pressure treated wood will be used' in form
    assert 'data-usual-comments="1. Quote valid for 30 days.' in form

    # Without scripts the page cannot change the box, so comments sent back untouched
    # are filled in from what was ticked when the quote is saved.
    owner.post("/quotes", quote_form(db, FENCE, number="1", comments=usual.replace("\n", "\r\n")))
    assert db.scalar(select(Quote).where(Quote.number == "1")).comments == fence_own
    owner.post("/quotes", quote_form(db, {**FENCE, **REFERENCE}, number="2", comments=usual))
    both = db.scalar(select(Quote).where(Quote.number == "2")).comments.splitlines()
    assert both[0] == "1. Appliances are not included."          # Pavilion comes first on the quote
    assert both[1].startswith("2. 50% deposit required") and both[2].startswith("3. Pressure treated wood")
    assert len(both) == 12 and both[-1].startswith("12. We will not be liable")   # 2 + 11, the shared one once
    owner.post("/quotes", quote_form(db, {"Optional items": [("Swing daybed", "1", "2500")]}, number="3", comments=usual))
    assert db.scalar(select(Quote).where(Quote.number == "3")).comments == usual   # none of its own: the usual

    # What the owner typed is never replaced, and neither is what the page itself filled in.
    owner.post("/quotes", quote_form(db, FENCE, number="4", comments="1. Cash only."))
    assert db.scalar(select(Quote).where(Quote.number == "4")).comments == "1. Cash only."
    owner.post("/quotes", quote_form(db, FENCE, number="5", comments=usual, comments_live="1"))
    assert db.scalar(select(Quote).where(Quote.number == "5")).comments == usual

    # Editing: a quote whose comments are still the ticked categories' goes on following
    # them; one with comments of its own is left alone.
    one, four = (db.scalar(select(Quote).where(Quote.number == n)) for n in ("1", "4"))
    assert "data-comments-follow" in owner.get(f"/quotes/{one.id}/edit").text
    edit = owner.get(f"/quotes/{four.id}/edit").text
    assert "data-comments-follow" not in edit and comments_box(edit) == "1. Cash only."

    # Emptied, a category goes back to the usual comments.
    cleared = owner.post(f"/settings/quotes/categories/{fence.id}/comments", {"comments": ""})
    assert "Fence has no comments of its own now" in cleared.text
    owner.post("/quotes", quote_form(db, FENCE, number="6", comments=usual))
    assert db.scalar(select(Quote).where(Quote.number == "6")).comments == usual
    assert owner.post("/settings/quotes/categories/99999/comments", {"comments": "x"}).status_code == 404


def test_address_suggestions_come_from_the_app_itself(owner, db):
    ask = lambda text: owner.get("/quotes/addresses", params={"q": text}).json()  # noqa: E731
    assert ask("maple") == []                                    # nothing has been entered yet

    owner.post("/quotes", quote_form(db, FENCE, number="5465", address="#117 Maple street, Drayton.",
                                     city="Drayton, Ontario", customer_name="Pat Sample"))
    owner.post("/quotes", quote_form(db, REFERENCE, number="68027", address="4 Maple Syrup Drive", city="Brampton, Ontario"))
    owner.post("/quotes", quote_form(db, FENCE, number="5466", address="#117 maple  Street, Drayton.",
                                     city="Drayton, Ontario", customer_name="Pat Sample-Jones"))
    owner.post("/quotes", quote_form(db, FENCE, number="5467", address="Lot_7, 100% cedar", city="Caledon"))
    db.add(Project(section="fence", fence_type="single", name="22 Maple Grove Court", customer_name="R. Patel"))
    db.commit()

    # Each address once, however it was capitalised or spaced, with its latest quote's details.
    found = ask("maple")
    assert [f["address"] for f in found] == ["#117 maple  Street, Drayton.", "4 Maple Syrup Drive", "22 Maple Grove Court"]
    assert found[0] == {"address": "#117 maple  Street, Drayton.", "city": "Drayton, Ontario",
                        "customer": "Pat Sample-Jones", "note": f"Quote #5466, {TODAY:%b} {TODAY.year}"}
    assert found[2] == {"address": "22 Maple Grove Court", "city": "", "customer": "R. Patel", "note": "Project"}

    # What starts with the typed text comes first; a leading # does not get in the way.
    assert [f["address"] for f in ask("117")][0] == "#117 maple  Street, Drayton."
    assert [f["address"] for f in ask("4 map")] == ["4 Maple Syrup Drive"]
    # Capitals do not matter. (The copy of #117 typed with two spaces does not contain
    # "maple s", so the earlier, single-spaced copy is the one offered: still only once.)
    assert [f["address"] for f in ask("MAPLE S")] == ["4 Maple Syrup Drive", "#117 Maple street, Drayton."]
    # A customer's name finds their address too.
    assert [f["address"] for f in ask("pat sam")] == ["#117 maple  Street, Drayton."]
    assert [f["address"] for f in ask("patel")] == ["22 Maple Grove Court"]

    # One letter is not enough, and % and _ mean themselves, not "anything".
    assert ask("m") == [] and ask("") == [] and ask("%%") == []
    assert [f["address"] for f in ask("_7")] == ["Lot_7, 100% cedar"]
    assert [f["address"] for f in ask("100%")] == ["Lot_7, 100% cedar"]

    # Never more than a handful.
    for n in range(12):
        db.add(Project(section="other", name=f"Birchmount unit {n}"))
    db.commit()
    assert len(ask("birchmount")) == 8

    # The quote form carries the box, and offers the cities already used.
    form = owner.get("/quotes/new").text
    assert 'data-suggest="/quotes/addresses"' in form and 'name="city" value="" maxlength="160" list="past-cities"' in form
    for city in ("Brampton, Ontario", "Caledon", "Drayton, Ontario"):
        assert f'<option value="{city}"></option>' in form
    assert svc.past_cities(db) == ["Brampton, Ontario", "Caledon", "Drayton, Ontario"]


def test_quotes_need_login(anon):
    for url in ("/quotes", "/quotes/new", "/quotes/1/pdf", "/quotes/addresses?q=maple", "/settings/quotes", "/settings/quotes/logo"):
        response = anon.get(url, follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == "/login"
