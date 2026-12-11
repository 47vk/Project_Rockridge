"""Shows a quote's PDF pages as pictures, so it can be looked at in any browser.

Opening a PDF directly only works where the browser has its own PDF viewer. Many do
not (phones, embedded browsers) and offer the file as a download instead. Turning each
page into a picture on the server avoids that: what is shown is the PDF itself, page
for page, with nothing to install on the device.
"""
from __future__ import annotations

import io

try:  # the PDF is still made and downloadable without this; only the preview needs it
    import pypdfium2 as pdfium
except ImportError:  # pragma: no cover
    pdfium = None

SCALE = 2.0  # 144 dots per inch: sharp on screen without being heavy


def available() -> bool:
    return pdfium is not None


def page_count(pdf_bytes: bytes) -> int:
    if pdfium is None:
        return 0
    document = pdfium.PdfDocument(pdf_bytes)
    try:
        return len(document)
    finally:
        document.close()


def page_png(pdf_bytes: bytes, index: int) -> bytes | None:
    """One page as a PNG picture, or None when there is no such page."""
    if pdfium is None:
        return None
    document = pdfium.PdfDocument(pdf_bytes)
    try:
        if not 0 <= index < len(document):
            return None
        image = document[index].render(scale=SCALE).to_pil()
        out = io.BytesIO()
        image.save(out, format="PNG", optimize=True)
        return out.getvalue()
    finally:
        document.close()
