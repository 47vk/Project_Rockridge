"""Quotations: the business details and templates behind them, and reading the quote form."""
from __future__ import annotations

import re
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..db import get_setting, set_setting
from ..models import Quote, QuoteCategory, QuoteLine, QuoteSection, QuoteTemplateItem
from ..money import parse_cents
from ..util import parse_date

# What goes on every quote, editable under Settings > Quotes. These starting values
# are the ones on the business's existing quotation.
DEFAULTS = {
    "quote_company": "ROCKRIDGE BUILDERS LTD.",
    "quote_tagline": "GENERAL CONTRACTOR",
    "quote_contact": "(647) 801-8027\n(647) 994-9656\ninfo@rockridgebuilders.ca\nOntario, Canada.",
    "quote_thanks": "THANK YOU",
    "quote_total_note": "* Excludes HST",
    "quote_tax_rate": "13",  # percent, used when "Add HST" is ticked on a quote
    # Empty: the owner types the number on each quote. Put a number here in Settings
    # and each new quote is offered the next one instead.
    "quote_next_number": "",
    "quote_comments": (
        "1. Quote valid for 30 days.\n"
        "2. Any additional work requested by the client will be quoted separately.\n"
        "3. 50% deposit required on the arrival of material and remaining upon completion of work.\n"
        "4. Any changes are subject to additional fees.\n"
        "5. All materials remain the property of ROCKRIDGE BUILDERS LTD. until final payment is made in full.\n"
        "6. Appliances and accessories are not included unless specified."
    ),
}

STARTING_CATEGORIES = [
    ("Deck & Roof", "items", []),
    (
        "Pavilion",
        "items",
        [
            "Piers/ Foundation brackets",
            "48' x 20' PT structure roof and deck ( per sqft)",
            "Aluminium Post Wraping & Fascia detailing",
            "PVC Flooring ( per sqft)",
            "Pine wood ceiling & Staining ( per sqft)",
            "Flate roofing , gutter installation and downspot",
            "16' x 16' Kitchen PT structure",
            "Kitchen vaneer ( Flute panels)",
            "Sunroom accent wall ( Flute panels)",
            "Spa area front glass encloser",
            "New steps around hot tub and doors",
            "Demolation and disposal of old deck & Gravel Base",
            "LED strip light ( deck, roof & kitchen )",
            "Supply and installtion of 16 pot lights, 4 Lutron caseta switches with remotes, "
            "dedicated 50A circuit for hot tub.",
        ],
    ),
    ("Fence", "items", [
        "6' Fully Privacy Fence on left side",
        "6' Fully Privacy Fence on right side",
        "Enclosing on left",
        "Enclosing on right",
        "Double Door Gate",
        "Gate",
    ]),
    ("Optional items", "items", ["Swing daybed", "Ceiling fan ( basic variant )", "Post sconces"]),
    ("Permit", "amount", []),
]
FENCE_ITEMS = STARTING_CATEGORIES[2][2]
# Comments a category starts with, as on the business's own fence quotes. A category
# not listed here has none of its own and uses the usual comments above.
STARTING_COMMENTS = {
    "Fence": (
        "1. Pressure treated wood will be used with 6*6 Post, 2*4 Framing (three rails) , 2*6 Top plate.\n"
        "2. Gate design includes standard wooden gate with metal hinges and pull to open mechanism.\n"
        "3. 50% deposit required on the arrival of material and remaining upon completion of work.\n"
        "4. Home owner responsible for staking property limits where fence is to be installed and provide survey.\n"
        "5. Quote valid for seven days and any changes are subject to additional fees.\n"
        "6. All materials remain the property of ROCKRIDGE BUILDERS LTD. until final payment is made in full.\n"
        "7. The installer shall not be responsible in any way for damage or injury arising out of the installation.\n"
        "8. When replacing an existing fence minor misalignments in holes/posts is expected due to underlying "
        "soil conditions (concrete, rocks and tree roots)\n"
        "9. The fence would require drops as per grading and gaps can be expected as a result of grading.\n"
        "10. The minor damages could be expected to the grass as a result of auger movement "
        "(Though we will take due care and precaution to prevented)\n"
        "11. We will not be liable so as not illegally allowed to lean a private home owner's fence over "
        "any of the city property."
    ),
}
SEED_VERSION = "3"  # 1: first templates, 2: Fence has items, 3: Fence has its own comments
LAYOUTS = {
    "sections": "Project quote",
    "simple": "Single table",
}
FIRST_NUMBER = "1001"  # the first quote's number when nothing else decides it

EXTRA_ROWS = 2  # blank rows offered under each section, for lines not in the template
MAX_ROWS = 80


def seed_quote_templates(db: Session) -> None:
    """First run only: the business details and the starting categories."""
    for key, value in DEFAULTS.items():
        if get_setting(db, key, None) is None:
            set_setting(db, key, value)
    if db.scalar(select(func.count()).select_from(QuoteCategory)) == 0:
        for position, (name, kind, items) in enumerate(STARTING_CATEGORIES):
            category = QuoteCategory(
                name=name, kind=kind, position=position, comments=STARTING_COMMENTS.get(name, "")
            )
            category.items = [
                QuoteTemplateItem(description=text, position=index) for index, text in enumerate(items)
            ]
            db.add(category)
        set_setting(db, "quote_templates_seed", SEED_VERSION)
        return

    # A database set up before the Fence template was complete gets the missing part,
    # once, and only where the owner has not already filled it in themselves.
    reached = get_setting(db, "quote_templates_seed", "1")
    if reached in ("1", "2"):
        fence = db.scalar(select(QuoteCategory).where(func.lower(QuoteCategory.name) == "fence"))
        if fence is not None:
            if reached == "1" and fence.kind == "items" and not fence.items:
                fence.items = [
                    QuoteTemplateItem(description=text, position=index) for index, text in enumerate(FENCE_ITEMS)
                ]
            if not fence.comments.strip():
                fence.comments = STARTING_COMMENTS["Fence"]
        set_setting(db, "quote_templates_seed", SEED_VERSION)


def business(db: Session) -> dict[str, str]:
    """The business details printed on a quote."""
    return {key: get_setting(db, key, default) for key, default in DEFAULTS.items()}


def categories(db: Session) -> list[QuoteCategory]:
    return list(db.scalars(select(QuoteCategory).order_by(QuoteCategory.position, QuoteCategory.id)))


# ---------- comments ----------
#
# The owner keeps one list of usual comments, and may give any category a list of its
# own (Settings > Quotes). A quote starts with the lists of the categories ticked on it.

_LINE_BREAK = re.compile(r"\r\n|\r|\n")
_NUMBERED = re.compile(r"\d{1,3}[.)]\s+")  # "3. " or "3) " at the start of a comment


def combine_comments(usual: str, own: list[str]) -> str:
    """The comments a quote starts with.

    `own` holds the comments of each ticked category, in the order the categories are
    on the quote. Those that have comments supply them, one list after another; when
    none of them has any, the usual comments are used. A comment that appears twice is
    kept once, and numbered comments are numbered again from 1, so lists joined
    together still read 1, 2, 3. app.js does the same as categories are ticked.
    """
    sources = [text for text in own if text.strip()] or [usual]
    seen: set[str] = set()
    lines: list[str] = []
    number = 0
    for text in sources:
        for raw in _LINE_BREAK.split(text):
            line = raw.strip()
            if not line:
                continue
            numbered = _NUMBERED.match(line)
            body = line[numbered.end():] if numbered else line
            key = " ".join(body.split()).lower()
            if not key or key in seen:
                continue
            seen.add(key)
            if numbered:
                number += 1
                lines.append(f"{number}. {body}")
            else:
                lines.append(line)
    return "\n".join(lines)


def same_comments(one: str, other: str) -> bool:
    """True when two comment texts say the same thing, whatever their line endings."""
    def tidy(text: str) -> list[str]:
        return [line.strip() for line in _LINE_BREAK.split(text) if line.strip()]
    return tidy(one) == tidy(other)


def usual_comments(db: Session) -> str:
    return get_setting(db, "quote_comments", DEFAULTS["quote_comments"])


def starting_comments(db: Session, names: list[str]) -> str:
    """The comments for a quote with the named categories ticked, in that order."""
    own = {category.name.lower(): category.comments for category in categories(db)}
    return combine_comments(usual_comments(db), [own.get(name.lower(), "") for name in names])


def next_number(db: Session) -> str:
    """A number no other quote has, offered on every new quote.

    It starts from the next number set in Settings when there is one. Otherwise it
    follows on from the highest number used so far, or starts at 1001. Either way it
    is moved past any number already taken, so two quotes never share one.
    """
    used = set(db.scalars(select(Quote.number)))
    candidate = get_setting(db, "quote_next_number", "").strip()
    if not candidate:
        numeric = [int(number) for number in used if number.isdigit()]
        candidate = str(max(numeric) + 1) if numeric else FIRST_NUMBER
    while candidate in used and candidate.isdigit():
        candidate = str(int(candidate) + 1).zfill(len(candidate))
    return candidate


def tax_rate_bp(db: Session) -> int:
    """The HST rate from Settings, in hundredths of a percent. 13% when it is unreadable."""
    try:
        return parse_rate(get_setting(db, "quote_tax_rate", DEFAULTS["quote_tax_rate"]))
    except ValueError:
        return 1300


def parse_rate(text: str) -> int:
    """'13' -> 1300, '13.5%' -> 1350. Raises ValueError with a readable message."""
    cleaned = text.replace("%", "").replace(" ", "")
    if not _QTY.fullmatch(cleaned):
        raise ValueError(f"'{text}' is not a valid percentage.")
    whole, _, decimals = cleaned.partition(".")
    basis_points = int(whole or "0") * 100 + int(decimals.ljust(2, "0") or "0")
    if basis_points > 10000:
        raise ValueError("The HST rate cannot be more than 100%.")
    return basis_points


def remember_number(db: Session, number: str) -> None:
    """Where numbering is switched on in Settings, the next quote starts one higher
    than the one just saved. Where it is not, the field stays empty every time."""
    current = get_setting(db, "quote_next_number", "").strip()
    if current.isdigit() and number.isdigit() and int(number) >= int(current):
        set_setting(db, "quote_next_number", str(int(number) + 1).zfill(len(number)))


# ---------- quantities ----------

_QTY = re.compile(r"\d+(\.\d{0,2})?|\.\d{1,2}")


def parse_qty(text: str) -> int:
    """'960' -> 96000, '12.5' -> 1250. Raises ValueError with a readable message."""
    cleaned = text.replace(",", "").replace(" ", "")
    if not _QTY.fullmatch(cleaned):
        raise ValueError(f"'{text}' is not a valid quantity (use a number, at most two decimals).")
    whole, _, decimals = cleaned.partition(".")
    if len(whole) > 7:
        raise ValueError("That quantity is too large.")
    hundredths = int(whole or "0") * 100 + int(decimals.ljust(2, "0") or "0")
    if hundredths == 0:
        raise ValueError("The quantity cannot be zero.")
    return hundredths


# ---------- the quote form ----------
#
# The form shows one block per section. Every field name carries the block's key:
#   keys                     the blocks on the form, in order: "c3,c1,s12"
#   sel_<key>                ticked when the section is on the quote
#   name_<key>, kind_<key>   what the section is
#   amount_<key>             the figure, for a single-amount section such as Permit
#   desc_<key>_<n>, qty_<key>_<n>, price_<key>_<n>   the rows of an items section

def form_sections(db: Session, quote: Quote | None, f: dict[str, str] | None = None) -> list[dict]:
    """The blocks to show on the quote form.

    For a new quote: one block per category, none selected, rows from its template.
    For a saved quote: its own sections first (selected, with their saved rows), then
    the categories it does not use yet. When `f` is given (the form came back with a
    mistake in it), every value is taken from what was typed.
    """
    blocks: list[dict] = []
    used_names: set[str] = set()
    every = categories(db)
    # Each block carries the comments of the category it is named after, so the form
    # can fill the comments box as blocks are ticked.
    own = {category.name.lower(): category.comments for category in every}

    if f is not None and f.get("keys"):
        for key in [k for k in f["keys"].split(",") if re.fullmatch(r"[cs]\d+", k)]:
            rows = []
            for n in _row_numbers(f, key):
                rows.append(
                    {
                        "description": f.get(f"desc_{key}_{n}", ""),
                        "qty": f.get(f"qty_{key}_{n}", ""),
                        "price": f.get(f"price_{key}_{n}", ""),
                    }
                )
            blocks.append(
                {
                    "key": key,
                    "name": f.get(f"name_{key}", ""),
                    "kind": f.get(f"kind_{key}", "items"),
                    "selected": bool(f.get(f"sel_{key}")),
                    "amount": f.get(f"amount_{key}", ""),
                    "rows": rows,
                    "comments": own.get(f.get(f"name_{key}", "").lower(), ""),
                }
            )
        return blocks

    if quote is not None:
        for section in quote.sections:
            used_names.add(section.name.lower())
            rows = [
                {
                    "description": line.description,
                    "qty": line.qty_text,
                    "price": _plain(line.unit_price_cents),
                }
                for line in section.lines
            ]
            rows += [_blank_row() for _ in range(EXTRA_ROWS)]
            blocks.append(
                {
                    "key": f"s{section.id}",
                    "name": section.name,
                    "kind": section.kind,
                    "selected": True,
                    "amount": _plain(section.amount_cents) if section.kind == "amount" else "",
                    "rows": rows,
                    "comments": own.get(section.name.lower(), ""),
                }
            )

    for category in every:
        if category.name.lower() in used_names:
            continue
        rows = [{"description": item.description, "qty": "", "price": ""} for item in category.items]
        rows += [_blank_row() for _ in range(EXTRA_ROWS)]
        blocks.append(
            {
                "key": f"c{category.id}",
                "name": category.name,
                "kind": category.kind,
                "selected": False,
                "amount": "",
                "rows": rows if category.kind == "items" else [],
                "comments": category.comments,
            }
        )
    return blocks


def _blank_row() -> dict:
    return {"description": "", "qty": "", "price": ""}


def _plain(cents: int | None) -> str:
    if cents is None:
        return ""
    return f"{cents // 100}.{cents % 100:02d}"


def _row_numbers(f: dict[str, str], key: str) -> list[int]:
    pattern = re.compile(rf"desc_{re.escape(key)}_(\d+)")
    numbers = sorted({int(m.group(1)) for name in f if (m := pattern.fullmatch(name))})
    return numbers[:MAX_ROWS]


def read_quote_form(db: Session, f: dict[str, str], *, editing: Quote | None = None) -> tuple[dict, list[dict], list[str]]:
    """Validate the quote form.

    Returns the quote's own fields, its sections (each with its lines) and a list of
    problems. A row goes on the quote only when a quantity is typed in it.
    """
    errors: list[str] = []
    # HST: ticked means add it. A quote that already carries a rate keeps that rate when
    # it is saved again; a newly ticked one takes the rate now in Settings.
    tax = None
    if f.get("add_tax"):
        tax = editing.tax_rate_bp if editing is not None and editing.tax_rate_bp is not None else tax_rate_bp(db)
    head: dict = {
        "number": f.get("number", "")[:30],
        "address": f.get("address", "")[:160],
        "city": f.get("city", "")[:160],
        "customer_name": f.get("customer_name", "")[:120],
        "comments": f.get("comments", "")[:6000],
        "layout": f.get("layout") if f.get("layout") in LAYOUTS else "sections",
        "tax_rate_bp": tax,
        "date": None,
    }
    if not head["number"]:
        errors.append("Enter the quote number.")
    else:
        clash = db.scalar(select(Quote).where(Quote.number == head["number"]))
        if clash is not None and (editing is None or clash.id != editing.id):
            errors.append(f"Quote #{head['number']} already exists. Use another number.")
    if not head["address"]:
        errors.append("Enter the address or job name that goes under the quote number.")
    try:
        head["date"] = parse_date(f.get("date"))
        if head["date"] is None:
            errors.append("Enter the quote date.")
    except ValueError as exc:
        errors.append(str(exc))

    sections: list[dict] = []
    for key in [k for k in f.get("keys", "").split(",") if re.fullmatch(r"[cs]\d+", k)]:
        if not f.get(f"sel_{key}"):
            continue
        name = f.get(f"name_{key}", "")[:120]
        kind = f.get(f"kind_{key}", "items")
        if not name or kind not in ("items", "amount"):
            continue

        if kind == "amount":
            amount = 0
            if f.get(f"amount_{key}"):
                try:
                    amount = parse_cents(f[f"amount_{key}"], allow_zero=True)
                except ValueError as exc:
                    errors.append(f"{name}: {exc}")
            sections.append({"name": name, "kind": kind, "amount_cents": amount, "lines": []})
            continue

        lines = []
        for n in _row_numbers(f, key):
            description = f.get(f"desc_{key}_{n}", "")[:400]
            qty_text = f.get(f"qty_{key}_{n}", "")
            price_text = f.get(f"price_{key}_{n}", "")
            if not qty_text:
                if price_text:
                    errors.append(
                        f"{name}: '{description or 'a row'}' has a price but no quantity. "
                        "Add the quantity, or clear the price to leave the row out."
                    )
                continue
            label = description or "a row with a quantity"
            if not description:
                errors.append(f"{name}: a row has a quantity but no description.")
            try:
                qty = parse_qty(qty_text)
            except ValueError as exc:
                errors.append(f"{name}, {label}: {exc}")
                continue
            price = 0
            if price_text:
                try:
                    price = parse_cents(price_text, allow_zero=True)
                except ValueError as exc:
                    errors.append(f"{name}, {label}: {exc}")
                    continue
            lines.append({"description": description, "qty_hundredths": qty, "unit_price_cents": price})
        if not lines:
            errors.append(f"{name} is selected but has no rows with a quantity. Fill one in, or untick {name}.")
        sections.append({"name": name, "kind": kind, "amount_cents": None, "lines": lines})

    if not sections:
        errors.append("Select at least one section for the quote.")

    # The page changes the comments as categories are ticked. A browser with scripts
    # switched off cannot, so when a new quote's comments come back exactly as the form
    # first showed them, they are filled in here from what was ticked.
    if editing is None and not f.get("comments_live") and same_comments(head["comments"], starting_comments(db, [])):
        head["comments"] = starting_comments(db, [section["name"] for section in sections])[:6000]
    return head, sections, errors


def apply_quote(quote: Quote, head: dict, sections: list[dict]) -> None:
    """Write the validated form onto the quote, replacing its sections and lines."""
    quote.number = head["number"]
    quote.date = head["date"]
    quote.address = head["address"]
    quote.city = head["city"]
    quote.customer_name = head["customer_name"]
    quote.comments = head["comments"]
    quote.layout = head["layout"]
    quote.tax_rate_bp = head["tax_rate_bp"]
    quote.sections = [
        QuoteSection(
            position=index,
            name=section["name"],
            kind=section["kind"],
            amount_cents=section["amount_cents"],
            lines=[QuoteLine(position=n, **line) for n, line in enumerate(section["lines"])],
        )
        for index, section in enumerate(sections)
    ]


def file_name(quote: Quote) -> str:
    """'Quote 1042 - 12 Example St.pdf', safe for any computer."""
    address = re.sub(r"[^A-Za-z0-9 ._-]+", "", quote.address).strip(" .")
    number = re.sub(r"[^A-Za-z0-9_-]+", "", quote.number)
    return f"Quote {number}{' - ' + address if address else ''}.pdf"


def blank_head(db: Session, today: date) -> dict[str, str]:
    """The top of a new quote: today's date, a number of its own and the usual comments
    (they change to a category's own comments once that category is ticked)."""
    return {
        "number": next_number(db),
        "date": today.isoformat(),
        "address": "",
        "city": "",
        "customer_name": "",
        "layout": "sections",
        "add_tax": "",
        "comments": starting_comments(db, []),
    }


def saved_head(quote: Quote) -> dict[str, str]:
    """A saved quote's own details, as the strings that fill the edit form."""
    return {
        "number": quote.number,
        "date": quote.date.isoformat(),
        "address": quote.address,
        "city": quote.city,
        "customer_name": quote.customer_name,
        "layout": quote.layout,
        "add_tax": "1" if quote.tax_rate_bp is not None else "",
        "comments": quote.comments,
    }
