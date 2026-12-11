"""Draws a quotation as a PDF, laid out like the business's existing quotes.

US Letter, measured in points. Page 1 carries the black header, the project total,
one table per section and the footer; the comments go on a page of their own.
Positions were taken from the reference quotation, so a quote that fits on one page
lines up with it.

Fonts: the reference is set in Century Gothic with a few labels in Arial.
  * Century Gothic is used where the machine has it (Windows with Office).
  * Otherwise a free font of the same design is used: TeX Gyre Adventor or URW Gothic,
    both installable on the server with apt.
  * The Arial labels use the PDF's built-in Helvetica, which needs no font file.
  * With none of those available everything falls back to Helvetica.
"""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from fpdf import FPDF

from ..models import Quote
from ..money import format_cents

PAGE_W, PAGE_H = 612.0, 792.0
BLACK = (0, 0, 0)
WHITE = (255, 255, 255)
GREY = (70, 70, 70)  # body text
RED = (255, 0, 0)  # a line priced at $0.00, as on the reference

LEFT = 78.0  # left edge of every table
SUMMARY_RIGHT = 325.0
TABLE_RIGHT = 447.0
COL_QTY, COL_PRICE, COL_TOTAL = 279.0, 326.0, 380.0
DESC_WIDTH = COL_QTY - LEFT - 3
CONTENT_BOTTOM = 645.0  # tables stop here, above the footer
CONTINUE_TOP = 62.0  # where tables start on a second page

# Regular and bold files of each acceptable font, best match first.
FONT_FILES = [
    ("gothic.ttf", "gothicb.ttf"),  # Century Gothic
    ("texgyreadventor-regular.otf", "texgyreadventor-bold.otf"),  # apt: fonts-texgyre
    ("urwgothic-book.otf", "urwgothic-demi.otf"),  # apt: fonts-urw-base35
]


def _font_dirs() -> list[Path]:
    dirs = []
    if os.environ.get("RIDGE_FONT_DIR"):
        dirs.append(Path(os.environ["RIDGE_FONT_DIR"]))
    if os.name == "nt":
        dirs.append(Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts")
        if os.environ.get("LOCALAPPDATA"):
            dirs.append(Path(os.environ["LOCALAPPDATA"]) / "Microsoft" / "Windows" / "Fonts")
    else:
        dirs += [
            Path("/usr/share/fonts"),
            Path("/usr/local/share/fonts"),
            Path("/usr/share/texmf/fonts"),
            Path.home() / ".fonts",
        ]
    return [d for d in dirs if d.is_dir()]


@lru_cache(maxsize=1)
def find_fonts() -> tuple[Path, Path] | None:
    """The regular and bold files of the best available font, or None."""
    found: dict[str, Path] = {}
    wanted = {name for pair in FONT_FILES for name in pair}
    for directory in _font_dirs():
        for root, _dirs, files in os.walk(directory):
            for name in files:
                if name.lower() in wanted:
                    found.setdefault(name.lower(), Path(root) / name)
    for regular, bold in FONT_FILES:
        if regular in found and bold in found:
            return found[regular], found[bold]
    return None


def font_in_use() -> str:
    """A short name for the font quotes are being set in, shown in Settings."""
    fonts = find_fonts()
    if fonts is None:
        return "Helvetica (no Century Gothic or look-alike found on this machine)"
    name = fonts[0].name.lower()
    if name.startswith("gothic"):
        return "Century Gothic"
    return "TeX Gyre Adventor" if name.startswith("texgyre") else "URW Gothic"


def _latin(text: str) -> str:
    """Text made safe for the built-in Helvetica, which only knows Latin-1."""
    swaps = {"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-", "…": "..."}
    for old, new in swaps.items():
        text = text.replace(old, new)
    return text.encode("latin-1", "replace").decode("latin-1")


class _QuotePDF(FPDF):
    def __init__(self) -> None:
        super().__init__(unit="pt", format="Letter")
        self.set_auto_page_break(False)
        self.set_margins(0, 0, 0)
        self.c_margin = 0
        fonts = find_fonts()
        self.main = "helvetica"
        if fonts is not None:
            self.add_font("quote", "", fonts[0])
            self.add_font("quote", "B", fonts[1])
            self.main = "quote"

    # --- small helpers ---

    def put(self, x: float, y: float, text: str, *, size: float, bold: bool = False,
            color: tuple = GREY, arial: bool = False) -> float:
        """Write one line with its baseline at y. Returns the width it took."""
        family = "helvetica" if arial else self.main
        if family == "helvetica":
            text = _latin(text)
        self.set_font(family, "B" if bold else "", size)
        self.set_text_color(*color)
        self.text(x, y, text)
        return self.get_string_width(text)

    def rule(self, x1: float, x2: float, y: float, width: float = 0.6) -> None:
        self.set_draw_color(*BLACK)
        self.set_line_width(width)
        self.line(x1, y, x2, y)

    def block(self, x: float, y: float, w: float, h: float) -> None:
        self.set_fill_color(*BLACK)
        self.rect(x, y, w, h, style="F")

    def wrap(self, text: str, width: float, *, size: float, bold: bool = False) -> list[str]:
        self.set_font(self.main, "B" if bold else "", size)
        if self.main == "helvetica":
            text = _latin(text)
        lines = self.multi_cell(width, size, text, dry_run=True, output="LINES", align="L")
        return [line for line in lines if line.strip()] or [""]

    def fit(self, text: str, width: float, *, size: float, smallest: float, bold: bool = False) -> float:
        """The largest size, from `size` down to `smallest`, at which text fits the width."""
        while size > smallest:
            self.set_font(self.main, "B" if bold else "", size)
            if self.get_string_width(text) <= width:
                break
            size -= 0.5
        return size

    # --- the parts of the page ---

    def header_band(self, quote: Quote, biz: dict[str, str], logo: Path | None) -> None:
        self.block(51.5, 59, 328, 79)
        self.block(551, 59, 11, 80)

        name_x = 80.0
        if logo is not None:
            try:
                info = self.image(str(logo), x=66, y=75.5, h=46)
                name_x = 66 + info.rendered_width + 12
            except Exception:  # an unreadable logo must never stop a quote
                name_x = 80.0
        room = 379.5 - 12 - name_x
        company = biz["quote_company"]
        size = self.fit(company, room, size=15.5, smallest=8, bold=True)
        self.put(name_x, 99, company, size=size, bold=True, color=WHITE)
        self.put(name_x, 111.5, biz["quote_tagline"], size=6, bold=True, color=WHITE)

        x, room = 448.0, 551 - 448 - 6
        number = f"QUOTE #{quote.number}"
        number_size = self.fit(number, room, size=9.5, smallest=6.5, bold=True)
        if quote.layout == "simple":
            # The fence format: number, then date. The address is in the "For" block below.
            self.put(x, 98, number, size=number_size, bold=True, color=BLACK)
            self.put(x, 110.5, quote.date.isoformat(), size=7, color=BLACK)
            return
        self.put(x, 84.5, quote.date.isoformat(), size=5.5)
        self.put(x, 98, number, size=number_size, bold=True, color=BLACK)
        y = 112.0
        size = self.fit(quote.address, room, size=8, smallest=6.5, bold=True)
        for line in self.wrap(quote.address, room, size=size, bold=True)[:3]:
            self.put(x, y, line, size=size, bold=True, color=BLACK)
            y += size + 2
        for extra in (quote.city, quote.customer_name):
            if extra:
                for line in self.wrap(extra, room, size=7)[:2]:
                    self.put(x, y + 2, line, size=7, color=BLACK)
                    y += 9

    def footer_band(self, biz: dict[str, str]) -> None:
        lines = [line.strip() for line in biz["quote_contact"].splitlines() if line.strip()][:6]
        step = 10.6
        top = 718 - step * len(lines) + 3 if len(lines) > 4 else 676
        self.block(51.5, min(top, 676), 9.5, 718 - min(top, 676))
        y = min(top, 676) + 7.5
        for line in lines:
            self.put(78.5, y, line, size=7, color=BLACK)
            y += step

        self.block(379, 661.5, 183, 72.5)
        thanks = biz["quote_thanks"]
        size = self.fit(thanks, 165, size=11.5, smallest=7, bold=True)
        self.set_font(self.main, "B", size)
        width = self.get_string_width(thanks if self.main != "helvetica" else _latin(thanks))
        self.put(379 + (183 - width) / 2, 702, thanks, size=size, bold=True, color=WHITE)

    def summary(self, quote: Quote, biz: dict[str, str], top: float) -> float:
        """The 'project total' box. Returns where the next thing can start."""
        self.rule(LEFT, SUMMARY_RIGHT, top)
        self.put(LEFT + 1, top + 8.5, "PROJECT TOTAL", size=5.5, bold=True, color=BLACK)
        self.put(COL_QTY, top + 8.5, "TOTAL", size=5.5, bold=True, color=BLACK)
        self.rule(LEFT, SUMMARY_RIGHT, top + 13, 1.1)
        y = top + 26.5
        for section in quote.sections:
            self.put(LEFT + 1, y, section.name, size=7)
            self.put(COL_QTY, y, format_cents(section.subtotal_cents), size=7)
            y += 13.4
        y -= 3.5
        self.rule(LEFT, SUMMARY_RIGHT, y)
        if quote.tax_rate_bp is None:
            note = biz["quote_total_note"]
        else:
            # HST added: the subtotal and the tax, then a total that includes it.
            self.put(LEFT + 1, y + 11, "Subtotal", size=7)
            self.put(COL_QTY, y + 11, format_cents(quote.subtotal_cents), size=7)
            self.put(LEFT + 1, y + 24.4, f"HST {quote.tax_rate_text}%", size=7)
            self.put(COL_QTY, y + 24.4, format_cents(quote.tax_cents), size=7)
            y += 31
            self.rule(LEFT, SUMMARY_RIGHT, y)
            note = "Total, HST included"
        self.put(LEFT + 4, y + 10, note, size=5.8, color=BLACK, arial=True)
        self.put(COL_QTY, y + 10, format_cents(quote.total_cents), size=7, bold=True, color=BLACK, arial=True)
        self.rule(LEFT, SUMMARY_RIGHT, y + 15.5, 1.1)
        return y + 30

    def for_block(self, quote: Quote, top: float) -> float:
        """The fence format's 'For' block: who and where the quote is for."""
        self.rule(LEFT, SUMMARY_RIGHT, top)
        self.put(LEFT + 1, top + 8.5, "FOR", size=5.5, bold=True, color=BLACK)
        self.rule(LEFT, SUMMARY_RIGHT, top + 13, 1.1)
        y = top + 26.5
        width = SUMMARY_RIGHT - LEFT - 4
        for text in (quote.customer_name, quote.address, quote.city):
            if text:
                for line in self.wrap(text, width, size=7)[:3]:
                    self.put(LEFT + 1, y, line, size=7, color=BLACK)
                    y += 11.5
        return y + 16

    def table_head(self, name: str, top: float, last: str = "TOTAL") -> float:
        self.rule(LEFT, TABLE_RIGHT, top)
        width = self.put(LEFT + 1, top + 8.5, name, size=5.5, bold=True, arial=True)
        self.set_draw_color(*GREY)
        self.set_line_width(0.4)
        self.line(LEFT + 1, top + 9.6, LEFT + 1 + width, top + 9.6)
        self.put(COL_QTY, top + 8.5, "QTY", size=5.5, bold=True)
        self.put(COL_PRICE, top + 8.5, "UNIT PRICE", size=5.5, bold=True)
        self.put(COL_TOTAL + (17 if last == "TOTAL" else 4), top + 8.5, last, size=5.5, bold=True)
        self.rule(LEFT, TABLE_RIGHT, top + 14)
        return top + 14

    def item_row(self, line, y: float) -> None:
        """One item, with its first text line's baseline 12.5 below y."""
        text_lines = self.wrap(line.description, DESC_WIDTH, size=7)
        first = y + 12.5
        for index, text in enumerate(text_lines):
            self.put(LEFT + 1, first + 8.5 * index, text, size=7)
        middle = first + 8.5 * (len(text_lines) - 1) / 2
        money_color = RED if line.unit_price_cents == 0 else GREY
        self.put(COL_QTY, middle, line.qty_text, size=7)
        self.put(COL_PRICE, middle, format_cents(line.unit_price_cents), size=7, color=money_color)
        self.put(COL_TOTAL, middle, format_cents(line.total_cents), size=7, color=money_color)

    def row_height(self, description: str) -> float:
        count = len(self.wrap(description, DESC_WIDTH, size=7))
        return 13.2 if count == 1 else 8.5 * count + 7

    def total_line(self, y: float, label: str, value: str, *, strong: bool = False, detail: str = "") -> None:
        """A label and its figure under a table. `detail` follows the label in lighter
        type (the rate after SALES TAX), made smaller if it would run into the figure."""
        width = self.put(COL_PRICE, y, label, size=6.2, bold=True, arial=True)
        if detail:
            x = COL_PRICE + width + 2.5
            size = 6.2
            self.set_font("helvetica", "", size)
            while size > 4 and x + self.get_string_width(detail) > COL_TOTAL - 3:
                size -= 0.2
                self.set_font("helvetica", "", size)
            self.put(x, y, detail, size=size, arial=True)
        self.put(COL_TOTAL, y, value, size=7, bold=strong, color=BLACK, arial=True)


def render_quote(quote: Quote, biz: dict[str, str], logo: Path | None = None) -> bytes:
    """The finished PDF, as bytes."""
    pdf = _QuotePDF()
    pdf.set_title(_latin(f"Quote {quote.number} - {quote.address}"))
    pdf.set_author(_latin(biz["quote_company"]))
    pdf.set_creator("Ridge Finance")

    pdf.add_page()
    pdf.header_band(quote, biz, logo)
    pdf.footer_band(biz)

    def new_page() -> float:
        pdf.add_page()
        pdf.footer_band(biz)
        return CONTINUE_TOP

    if quote.layout == "simple":
        _simple_body(pdf, quote, biz, new_page)
    else:
        _sections_body(pdf, quote, biz, new_page)

    comments = [line.strip() for line in quote.comments.splitlines() if line.strip()]
    if comments:
        pdf.add_page()
        pdf.put(53, 66, "Comments:", size=10, bold=True, color=BLACK, arial=True)
        y = 93.0
        for comment in comments:
            lines = pdf.wrap(comment, 505, size=8.5)
            if y + 11 * len(lines) > 745:
                pdf.add_page()
                y = 66.0
            for text in lines:
                pdf.put(53, y, text, size=8.5, color=(35, 35, 35))
                y += 11
            y += 14
    return bytes(pdf.output())


def _sections_body(pdf: _QuotePDF, quote: Quote, biz: dict[str, str], new_page) -> None:
    """Project quote: the project total, then a table with its own subtotal for each part."""
    top = pdf.summary(quote, biz, 153)
    for section in quote.sections:
        if section.kind != "items":
            continue  # a single figure such as Permit appears in the project total only
        if top + 60 > CONTENT_BOTTOM:
            top = new_page()
        y = pdf.table_head(section.name, top)
        for line in section.lines:
            height = pdf.row_height(line.description)
            if y + height > CONTENT_BOTTOM:
                y = pdf.table_head(f"{section.name} (continued)", new_page())
            pdf.item_row(line, y)
            y += height
        if y + 36 > CONTENT_BOTTOM:
            y = new_page()
        y += 8
        pdf.rule(LEFT, TABLE_RIGHT, y)
        pdf.total_line(y + 17, "SUBTOTAL", format_cents(section.subtotal_cents), strong=True)
        pdf.rule(COL_PRICE - 1, TABLE_RIGHT, y + 22.5, 1.1)
        top = y + 33


def _simple_body(pdf: _QuotePDF, quote: Quote, biz: dict[str, str], new_page) -> None:
    """Single table, the fence format: a 'For' block, every item in one table headed
    'Your cost', then the subtotal, the sales tax and the total."""
    last = "YOUR COST"
    y = pdf.table_head("DESCRIPTION", pdf.for_block(quote, 153), last)
    item_sections = [s for s in quote.sections if s.kind == "items"]

    def room_for(height: float, y: float) -> float:
        if y + height > CONTENT_BOTTOM:
            return pdf.table_head("DESCRIPTION (continued)", new_page(), last)
        return y

    for section in quote.sections:
        if section.kind == "amount":
            # A single figure such as Permit: one row, with only its cost.
            y = room_for(13.2, y)
            pdf.put(LEFT + 1, y + 12.5, section.name, size=7)
            pdf.put(COL_TOTAL, y + 12.5, format_cents(section.subtotal_cents), size=7)
            y += 13.2
            continue
        if len(item_sections) > 1:
            # Several parts in one table: each starts with its name.
            y = room_for(13.2 * 2, y)
            pdf.put(LEFT + 1, y + 12.5, section.name, size=7, bold=True, color=BLACK)
            y += 13.2
        for line in section.lines:
            height = pdf.row_height(line.description)
            y = room_for(height, y)
            pdf.item_row(line, y)
            y += height

    if y + 62 > CONTENT_BOTTOM:
        y = new_page()
    y += 8
    pdf.rule(LEFT, TABLE_RIGHT, y)
    y += 17
    if quote.tax_rate_bp is not None:
        pdf.total_line(y, "SUBTOTAL", format_cents(quote.subtotal_cents))
        # The tax worked out in dollars, with its rate beside the label.
        pdf.total_line(y + 16, "SALES TAX", format_cents(quote.tax_cents), detail=f"{quote.tax_rate_text}%")
        y += 32
    pdf.total_line(y, "TOTAL", format_cents(quote.total_cents), strong=True)
    pdf.rule(COL_PRICE - 1, TABLE_RIGHT, y + 5.5, 1.1)
    if quote.tax_rate_bp is None:
        pdf.put(COL_PRICE, y + 16, biz["quote_total_note"], size=5.8, color=BLACK, arial=True)
