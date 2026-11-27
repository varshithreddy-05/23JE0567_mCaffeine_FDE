"""Generate our own test POs - layouts the four samples don't cover.

    python scripts/make_test_pdfs.py      -> tests/fixtures/*.pdf

Dev-only tool (uses PyMuPDF, not a runtime dependency). Outputs are committed,
so the test suite doesn't need PyMuPDF.

  variant_template.pdf  other labels ("Order No.", "Dated", "Supplier"), S.No + Particulars +
                        Quantity + Rate + Line Total columns, "Rs." amounts, a 3-line wrapped
                        description, a product literally named "Total Care", Sub Total + Grand Total
  multi_page.pdf        40 line items over 2 pages, header repeated on page 2, total at the end
  scanned_tilted.pdf    sample_1 rendered to an image, rotated 1.5 degrees, greyed: no text layer
  not_a_po.pdf          a perfectly readable PDF that is not a purchase order
  corrupt.pdf           starts with %PDF- but is garbage
"""
from __future__ import annotations

import io
import random
import sys
from pathlib import Path

import fitz  # PyMuPDF

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "tests" / "fixtures"


def _text(page, x, y, s, size=9, bold=False, right=False):
    font = "hebo" if bold else "helv"
    if right:
        x -= fitz.get_text_length(s, fontname=font, fontsize=size)
    page.insert_text((x, y), s, fontsize=size, fontname=font)


def variant_template() -> bytes:
    doc = fitz.open()
    p = doc.new_page(width=595, height=842)
    _text(p, 50, 50, "GREEN VALLEY PACKAGING CO.", 14, True)
    _text(p, 50, 66, "Supplier copy - Purchase Order", 9)
    _text(p, 50, 100, "Order No. : GV/PO/2026/0042", 10, True)
    _text(p, 545, 100, "Dated: 03/12/2026", 10, True, right=True)
    _text(p, 50, 118, "Supplier: Shree Labels Pvt. Ltd.", 10)
    _text(p, 545, 118, "Ship To: Bhiwandi Warehouse", 9, right=True)
    _text(p, 50, 132, "Plot 9, Vapi GIDC, Gujarat", 9)
    y = 170
    cols = [(50, "S.No", False), (85, "Item Code", False), (160, "Particulars", False),
            (400, "Quantity", True), (470, "Rate", True), (545, "Line Total", True)]
    for x, h, right in cols:
        _text(p, x, y, h, 9, True, right=right)
    rows = [
        ("1", "LB-101", ["Front label 60x40mm gloss"], "10,000", "0.75", "7,500.00"),
        ("2", "LB-102", ["Back label 60x80mm matte with", "variable batch printing and", "tamper-evident varnish"],
         "10,000", "1.20", "12,000.00"),
        ("3", "CT-550", ["Total Care shipper carton 5-ply"], "500", "38.50", "19,250.00"),
        ("4", "SL-009", ["Shrink sleeve 250ml"], "2,500", "2.10", "5,250.00"),
    ]
    y += 20
    for sr, sku, desc, qty, rate, amt in rows:
        _text(p, 50, y, sr)
        _text(p, 85, y, sku)
        _text(p, 400, y, qty, right=True)
        _text(p, 470, y, "Rs. " + rate, right=True)
        _text(p, 545, y, "Rs. " + amt, right=True)
        for k, d in enumerate(desc):
            _text(p, 160, y + 12 * k, d)
        y += 12 * len(desc) + 8
    y += 10
    _text(p, 470, y, "Sub Total", 9, True, right=True)
    _text(p, 545, y, "Rs. 44,000.00", 9, right=True)
    _text(p, 470, y + 14, "Grand Total", 10, True, right=True)
    _text(p, 545, y + 14, "Rs. 44,000.00/-", 10, True, right=True)
    _text(p, 50, y + 40, "Amount in words: Rupees Forty Four Thousand Only")
    _text(p, 50, y + 80, "Terms: Delivery within 15 days. Payment 30 days.")
    return doc.tobytes()


def multi_page() -> bytes:
    doc = fitz.open()
    rnd = random.Random(7)
    rows = []
    for i in range(40):
        qty, price = rnd.randint(1, 50) * 10, rnd.randint(500, 50000) / 100
        rows.append((f"RM-{100 + i}", f"Raw material grade {chr(65 + i % 26)} lot {i}", qty, price))
    total = 0.0
    y = 0
    page = None
    for sku, desc, qty, price in rows:
        if page is None or y > 780:
            page = doc.new_page(width=595, height=842)
            y = 60
            if doc.page_count == 1:
                _text(page, 50, y, "PURCHASE ORDER", 14, True)
                _text(page, 50, y + 22, "PO No: PO-2026-777", 10, True)
                _text(page, 545, y + 22, "Date: 01 Dec 2026", 10, True, right=True)
                _text(page, 50, y + 38, "Vendor : Deccan Chemicals LLP", 10)
                y += 70
            for x, h, r in [(50, "SKU", False), (120, "Description", False), (380, "Qty", True),
                            (460, "Unit Price", True), (545, "Amount", True)]:
                _text(page, x, y, h, 9, True, right=r)
            y += 18
        amt = round(qty * price, 2)
        total += amt
        _text(page, 50, y, sku)
        _text(page, 120, y, desc)
        _text(page, 380, y, f"{qty}", right=True)
        _text(page, 460, y, f"{price:,.2f}", right=True)
        _text(page, 545, y, f"{amt:,.2f}", right=True)
        y += 16
    _text(page, 460, y + 14, "PO TOTAL :", 10, True, right=True)
    _text(page, 545, y + 14, f"INR {total:,.2f}", 10, True, right=True)
    return doc.tobytes()


def scanned_tilted() -> bytes:
    from PIL import Image, ImageFilter, ImageOps
    src = fitz.open(ROOT / "samples" / "sample_1_digital.pdf")
    pix = src[0].get_pixmap(dpi=200)
    img = Image.open(io.BytesIO(pix.tobytes("png"))).convert("L")
    img = img.rotate(1.5, expand=False, fillcolor=255, resample=Image.BICUBIC)
    img = ImageOps.autocontrast(img.filter(ImageFilter.GaussianBlur(0.6)), cutoff=0)
    img = img.point(lambda v: min(255, v + 25))  # faint, like a tired scanner
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_image(page.rect, stream=buf.getvalue())
    return doc.tobytes(deflate=True)


def not_a_po() -> bytes:
    doc = fitz.open()
    p = doc.new_page(width=595, height=842)
    lines = ["Quarterly offsite agenda", "", "09:30 Welcome and coffee", "10:00 Brand strategy review",
             "11:30 Lunch at the terrace cafe", "14:00 Team building activities by the lake",
             "17:00 Closing remarks and travel back to the city"]
    for i, s in enumerate(lines):
        _text(p, 60, 80 + 18 * i, s, 11)
    return doc.tobytes()


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    for name, fn in [("variant_template", variant_template), ("multi_page", multi_page),
                     ("scanned_tilted", scanned_tilted), ("not_a_po", not_a_po)]:
        (OUT / f"{name}.pdf").write_bytes(fn())
        print("wrote", name)
    (OUT / "corrupt.pdf").write_bytes(b"%PDF-1.7\n" + bytes(random.Random(1).randbytes(2000)))
    print("wrote corrupt")
    return 0


if __name__ == "__main__":
    sys.exit(main())
