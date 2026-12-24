"""Quotations: build one from the category templates, then view or download it as a PDF.

The templates themselves (business details, logo, categories, items, usual comments)
are under Settings > Quotes, further down this file.
"""
from __future__ import annotations

import io
from collections import OrderedDict
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from ..auth import current_session
from ..db import get_db, set_setting
from ..models import Quote, QuoteCategory, QuoteSection, QuoteTemplateItem, rate_text
from ..money import format_cents
from ..services import deleting, invoices, quote_preview
from ..services import quotes as svc
from ..services.audit import audit, snapshot
from ..services.quote_pdf import font_in_use, render_invoice, render_quote
from ..web import form_dict, get_or_404, redirect, render, today_for

router = APIRouter(dependencies=[Depends(current_session)])

MAX_LOGO_BYTES = 3 * 1024 * 1024
TEMPLATES_URL = "/settings/quotes"


def _load(db: Session, quote_id: int) -> Quote:
    quote = db.scalar(
        select(Quote)
        .where(Quote.id == quote_id)
        .options(selectinload(Quote.sections).selectinload(QuoteSection.lines))
    )
    if quote is None:
        raise HTTPException(status_code=404)
    return quote


def logo_path(request: Request) -> Path:
    return request.app.state.settings.data_dir / "uploads" / "quote-logo.png"


def _logo_or_none(request: Request) -> Path | None:
    path = logo_path(request)
    return path if path.is_file() else None


# ---------- the quotes themselves ----------

@router.get("/quotes")
def quote_list(request: Request, db: Session = Depends(get_db)):
    """Every quote, newest first. `q` finds quotes by number, address, city or customer."""
    search = request.query_params.get("q", "").strip()[:80]
    query = select(Quote).options(selectinload(Quote.sections).selectinload(QuoteSection.lines))
    if search:
        like = f"%{search.lstrip('#')}%"
        query = query.where(
            or_(
                Quote.number.ilike(like),
                Quote.address.ilike(like),
                Quote.city.ilike(like),
                Quote.customer_name.ilike(like),
            )
        )
    quotes = db.scalars(query.order_by(Quote.date.desc(), Quote.id.desc()).limit(500)).all()
    return render(
        request,
        "quotes_list.html",
        nav="quotes",
        title="Quotes",
        quotes=quotes,
        search=search,
        total_count=db.scalar(select(func.count()).select_from(Quote)),
    )


def _form(request: Request, db: Session, *, quote: Quote | None, head: dict, f: dict | None,
          errors: list[str], status_code: int = 200):
    blocks = svc.form_sections(db, quote, f)
    usual = svc.usual_comments(db)
    # While the comments are still the ones the ticked categories give, the page keeps
    # them in step with what is ticked. Once the owner has changed them, it leaves them.
    expected = svc.combine_comments(usual, [block["comments"] for block in blocks if block["selected"]])
    return render(
        request,
        "quote_form.html",
        status_code=status_code,
        nav="quotes",
        title="Edit quote" if quote else "New quote",
        word="quote",
        base="/quotes",
        doc=quote,
        head=head,
        blocks=blocks,
        usual_comments=usual,
        comments_follow=svc.same_comments(head.get("comments", ""), expected),
        cities=svc.past_cities(db),
        errors=errors,
        note=svc.business(db)["quote_total_note"],
        extra_rows=svc.EXTRA_ROWS,
        layouts=svc.LAYOUTS,
        # A quote that already has HST keeps showing its own rate, not today's.
        tax_bp=quote.tax_rate_bp if quote is not None and quote.tax_rate_bp is not None else svc.tax_rate_bp(db),
    )


@router.get("/quotes/new")
def quote_new(request: Request, db: Session = Depends(get_db)):
    return _form(request, db, quote=None, head=svc.blank_head(db, today_for(request)), f=None, errors=[])


@router.get("/quotes/addresses")
def quote_addresses(request: Request, db: Session = Depends(get_db)):
    """Addresses already in the system that match what is being typed, for the suggestion
    box on the quote form. They come from this database only; no outside service is asked.
    (Declared before /quotes/{quote_id} so that "addresses" is not read as a quote's id.)"""
    return svc.past_addresses(db, request.query_params.get("q", ""))


@router.post("/quotes")
def quote_create(request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)):
    head, sections, errors = svc.read_quote_form(db, f)
    if errors:
        return _form(request, db, quote=None, head=f, f=f, errors=errors, status_code=400)
    quote = Quote()
    svc.apply_quote(quote, head, sections)
    db.add(quote)
    svc.remember_number(db, quote.number)
    audit(db, request, "create", quote)
    db.commit()
    return redirect(request, f"/quotes/{quote.id}", f"Quote #{quote.number} saved.")


_pdf_cache: OrderedDict[int, bytes] = OrderedDict()


def pdf_bytes(request: Request, db: Session, quote, *, invoice: bool = False) -> bytes:
    """The PDF of a quote, or of an invoice. The last few are kept, so showing one page
    by page does not draw the same PDF again for every page. The key covers everything
    that is printed, so a changed quote, template detail or logo always gives a fresh PDF."""
    biz = invoices.details(db) if invoice else svc.business(db)
    logo = _logo_or_none(request)
    key = hash((
        invoice, quote.id, quote.number, quote.date, quote.address, quote.city,
        quote.note if invoice else quote.comments,
        quote.customer_name, quote.layout, quote.tax_rate_bp,
        tuple(
            (s.name, s.kind, s.amount_cents, tuple(
                (line.description, line.qty_hundredths, line.unit_price_cents) for line in s.lines
            ))
            for s in quote.sections
        ),
        tuple(sorted(biz.items())),
        logo.stat().st_mtime_ns if logo else None,
    ))
    if key not in _pdf_cache:
        _pdf_cache[key] = (render_invoice if invoice else render_quote)(quote, biz, logo)
        while len(_pdf_cache) > 8:
            _pdf_cache.popitem(last=False)
    _pdf_cache.move_to_end(key)
    return _pdf_cache[key]


def _pdf_bytes(request: Request, db: Session, quote: Quote) -> bytes:
    return pdf_bytes(request, db, quote)


@router.get("/quotes/{quote_id}")
def quote_detail(quote_id: int, request: Request, db: Session = Depends(get_db)):
    """The quote as it prints: each page of its PDF shown as a picture."""
    quote = _load(db, quote_id)
    pages = quote_preview.page_count(_pdf_bytes(request, db, quote)) if quote_preview.available() else 0
    return render(
        request,
        "quote_detail.html",
        nav="quotes",
        title=f"Quote #{quote.number}",
        quote=quote,
        pages=pages,
        note=svc.business(db)["quote_total_note"],
    )


@router.get("/quotes/{quote_id}/page/{number}.png")
def quote_page(quote_id: int, number: int, request: Request, db: Session = Depends(get_db)):
    """Page `number` (from 1) of the quote's PDF, as a picture for the page above."""
    quote = _load(db, quote_id)
    picture = quote_preview.page_png(_pdf_bytes(request, db, quote), number - 1)
    if picture is None:
        raise HTTPException(status_code=404)
    return Response(content=picture, media_type="image/png")


@router.get("/quotes/{quote_id}/edit")
def quote_edit_form(quote_id: int, request: Request, db: Session = Depends(get_db)):
    quote = _load(db, quote_id)
    return _form(request, db, quote=quote, head=svc.saved_head(quote), f=None, errors=[])


@router.post("/quotes/{quote_id}")
def quote_update(
    quote_id: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    quote = _load(db, quote_id)
    head, sections, errors = svc.read_quote_form(db, f, editing=quote)
    if errors:
        return _form(request, db, quote=quote, head=f, f=f, errors=errors, status_code=400)
    before = snapshot(quote) | {"total_cents": quote.total_cents}
    svc.apply_quote(quote, head, sections)
    db.flush()
    svc.remember_number(db, quote.number)
    audit(db, request, "update", quote, before=before)
    db.commit()
    return redirect(request, f"/quotes/{quote.id}", f"Quote #{quote.number} updated.")


@router.post("/quotes/{quote_id}/delete")
def quote_delete(quote_id: int, request: Request, db: Session = Depends(get_db)):
    quote = _load(db, quote_id)
    number = quote.number
    deleting.delete_entry(db, request, quote)
    db.commit()
    return redirect(request, "/quotes", f"Quote #{number} deleted. It is listed in the history.")


@router.get("/quotes/{quote_id}/pdf")
def quote_pdf(quote_id: int, request: Request, db: Session = Depends(get_db)):
    """The quote as a PDF: shown in the browser, or downloaded with ?download=1."""
    quote = _load(db, quote_id)
    data = _pdf_bytes(request, db, quote)
    how = "attachment" if request.query_params.get("download") else "inline"
    return Response(
        content=data,
        media_type="application/pdf",
        headers={"Content-Disposition": f'{how}; filename="{svc.file_name(quote)}"'},
    )


# ---------- Settings > Quotes: business details, logo, comments, templates ----------

def _templates_page(request: Request, db: Session):
    return render(
        request,
        "quote_settings.html",
        nav="settings",
        title="Quote and invoice settings",
        biz=svc.business(db),
        categories=db.scalars(
            select(QuoteCategory)
            .options(selectinload(QuoteCategory.items))
            .order_by(QuoteCategory.position, QuoteCategory.id)
        ).all(),
        inv=invoices.settings(db),
        next_invoice=svc.next_number(db, svc.INVOICE),
        has_logo=_logo_or_none(request) is not None,
        font=font_in_use(),
    )


@router.get(TEMPLATES_URL)
def quote_settings(request: Request, db: Session = Depends(get_db)):
    return _templates_page(request, db)


@router.post(TEMPLATES_URL + "/business")
def quote_business_save(request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)):
    company = f.get("quote_company", "")[:80]
    if not company:
        return redirect(request, TEMPLATES_URL, "Enter the company name that goes on the quote.", "error")
    number = f.get("quote_next_number", "")[:30]
    if "quote_tax_rate" in f:
        try:
            rate = svc.parse_rate(f["quote_tax_rate"])
        except ValueError as exc:
            return redirect(request, TEMPLATES_URL, f"HST rate: {exc}", "error")
        set_setting(db, "quote_tax_rate", rate_text(rate))
    set_setting(db, "quote_company", company)
    set_setting(db, "quote_tagline", f.get("quote_tagline", "")[:80])
    set_setting(db, "quote_contact", f.get("quote_contact", "")[:400])
    set_setting(db, "quote_thanks", f.get("quote_thanks", "")[:40])
    set_setting(db, "quote_total_note", f.get("quote_total_note", "")[:60])
    set_setting(db, "quote_next_number", number)
    audit(db, request, "update", entity="settings")
    db.commit()
    return redirect(request, TEMPLATES_URL, "Business details saved.")


@router.post(TEMPLATES_URL + "/comments")
def quote_comments_save(request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)):
    set_setting(db, "quote_comments", f.get("quote_comments", "")[:6000])
    audit(db, request, "update", entity="settings")
    db.commit()
    return redirect(
        request, TEMPLATES_URL + "#comments",
        "Usual comments saved. New quotes start with them, unless a ticked category has comments of its own.",
    )


@router.get(TEMPLATES_URL + "/logo")
def quote_logo(request: Request):
    path = _logo_or_none(request)
    if path is None:
        raise HTTPException(status_code=404)
    return Response(content=path.read_bytes(), media_type="image/png")


@router.post(TEMPLATES_URL + "/logo")
async def quote_logo_upload(request: Request, db: Session = Depends(get_db)):
    """Store the uploaded logo. It is re-drawn as a PNG here, so only a real picture is kept."""
    from PIL import Image, UnidentifiedImageError

    form = await request.form()
    if form.get("remove"):
        path = logo_path(request)
        if path.is_file():
            path.unlink()
        audit(db, request, "delete", entity="quote_logo")
        db.commit()
        return redirect(request, TEMPLATES_URL + "#logo", "Logo removed.")

    upload = form.get("logo")
    data = await upload.read() if hasattr(upload, "read") else b""
    if not data:
        return redirect(request, TEMPLATES_URL + "#logo", "Choose a picture to upload.", "error")
    if len(data) > MAX_LOGO_BYTES:
        return redirect(request, TEMPLATES_URL + "#logo", "That picture is too large. Use one under 3 MB.", "error")
    try:
        image = Image.open(io.BytesIO(data))
        if image.format not in ("PNG", "JPEG"):
            raise UnidentifiedImageError
        image.load()
    except Exception:
        return redirect(request, TEMPLATES_URL + "#logo", "Upload a PNG or JPEG picture.", "error")
    image = image.convert("RGBA")
    image.thumbnail((900, 450))
    path = logo_path(request)
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, format="PNG")
    audit(db, request, "update", entity="quote_logo")
    db.commit()
    return redirect(request, TEMPLATES_URL + "#logo", "Logo saved. It appears in the header of every quote.")


def _name_taken(db: Session, name: str, exclude_id: int | None = None) -> bool:
    query = select(QuoteCategory.id).where(func.lower(QuoteCategory.name) == name.lower())
    if exclude_id is not None:
        query = query.where(QuoteCategory.id != exclude_id)
    return db.scalar(query) is not None


def _anchor(category_id: int) -> str:
    return f"{TEMPLATES_URL}#category-{category_id}"


@router.post(TEMPLATES_URL + "/categories")
def category_add(request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)):
    name = f.get("name", "")[:120]
    kind = f.get("kind", "items")
    if not name or kind not in ("items", "amount"):
        return redirect(request, TEMPLATES_URL + "#categories", "Enter the category name.", "error")
    if _name_taken(db, name):
        return redirect(request, TEMPLATES_URL + "#categories", f"{name} already exists.", "error")
    last = db.scalar(select(func.max(QuoteCategory.position))) or 0
    category = QuoteCategory(name=name, kind=kind, position=last + 1)
    db.add(category)
    audit(db, request, "create", category)
    db.commit()
    return redirect(request, _anchor(category.id), f"{name} added.")


@router.post(TEMPLATES_URL + "/categories/{cid}")
def category_change(
    cid: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    """Rename a category, move it up or down the list, or delete it with its items."""
    category = get_or_404(db, QuoteCategory, cid)
    action = f.get("action", "rename")

    if action == "delete":
        name = category.name
        # Its items go with it. Each gets a history line of its own, as anything does that
        # is deleted along with something else: the history is also what keeps a number
        # from ever being given out twice (db.py).
        for item in category.items:
            deleting.record(db, request, item, part_of=f"Quote category {name}")
        deleting.record(db, request, category)
        db.delete(category)
        db.commit()
        return redirect(
            request, TEMPLATES_URL + "#categories", f"{name} deleted. Quotes already written keep it."
        )

    if action in ("up", "down"):
        ordered = svc.categories(db)
        index = next(i for i, c in enumerate(ordered) if c.id == cid)
        other = index - 1 if action == "up" else index + 1
        if 0 <= other < len(ordered):
            ordered[index], ordered[other] = ordered[other], ordered[index]
            for position, item in enumerate(ordered):
                item.position = position
            db.commit()
        return redirect(request, _anchor(cid))

    name = f.get("name", "")[:120]
    if not name:
        return redirect(request, _anchor(cid), "Enter the category name.", "error")
    if _name_taken(db, name, exclude_id=cid):
        return redirect(request, _anchor(cid), f"{name} already exists.", "error")
    before = snapshot(category)
    category.name = name
    audit(db, request, "update", category, before=before)
    db.commit()
    return redirect(request, _anchor(cid), "Category renamed.")


@router.post(TEMPLATES_URL + "/categories/{cid}/comments")
def category_comments_save(
    cid: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    """The comments a quote starts with when this category is ticked. Empty: the usual ones."""
    category = get_or_404(db, QuoteCategory, cid)
    before = snapshot(category)
    category.comments = f.get("comments", "")[:6000]
    audit(db, request, "update", category, before=before)
    db.commit()
    if category.comments:
        message = f"Comments for {category.name} saved. New quotes with {category.name} ticked start with them."
    else:
        message = f"{category.name} has no comments of its own now. Quotes with it start with the usual comments."
    return redirect(request, _anchor(cid), message)


@router.post(TEMPLATES_URL + "/categories/{cid}/items")
def item_add(cid: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)):
    category = get_or_404(db, QuoteCategory, cid)
    if category.kind != "items":
        raise HTTPException(status_code=404)
    description = f.get("description", "")[:400]
    if not description:
        return redirect(request, _anchor(cid), "Type the item's description.", "error")
    last = max((item.position for item in category.items), default=-1)
    item = QuoteTemplateItem(category_id=cid, description=description, position=last + 1)
    db.add(item)
    audit(db, request, "create", item)
    db.commit()
    return redirect(request, _anchor(cid), "Item added.")


@router.post(TEMPLATES_URL + "/items/{item_id}")
def item_change(
    item_id: int, request: Request, db: Session = Depends(get_db), f: dict = Depends(form_dict)
):
    """Reword a template item, move it up or down, or delete it."""
    item = get_or_404(db, QuoteTemplateItem, item_id)
    cid = item.category_id
    action = f.get("action", "save")

    if action == "delete":
        deleting.record(db, request, item, part_of=f"Quote category {item.category.name}")
        db.delete(item)
        db.commit()
        return redirect(request, _anchor(cid), "Item deleted.")

    if action in ("up", "down"):
        ordered = list(item.category.items)
        index = next(i for i, row in enumerate(ordered) if row.id == item_id)
        other = index - 1 if action == "up" else index + 1
        if 0 <= other < len(ordered):
            ordered[index], ordered[other] = ordered[other], ordered[index]
            for position, row in enumerate(ordered):
                row.position = position
            db.commit()
        return redirect(request, _anchor(cid))

    description = f.get("description", "")[:400]
    if not description:
        return redirect(request, _anchor(cid), "An item needs a description. Use Delete to remove it.", "error")
    before = snapshot(item)
    item.description = description
    audit(db, request, "update", item, before=before)
    db.commit()
    return redirect(request, _anchor(cid), "Item saved.")
