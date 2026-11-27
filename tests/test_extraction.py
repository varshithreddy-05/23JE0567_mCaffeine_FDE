"""Golden tests: the four brief samples plus our own adversarial PDFs, end to end."""
from __future__ import annotations

from datetime import date
from decimal import Decimal as D

import pytest
from conftest import FIXTURES, SAMPLES

from app.config import Settings
from app.extraction.pipeline import UnreadablePdf, extract
from app.extraction.sources import ocr_available

NO_OCR = Settings(ocr_enabled=False)
WITH_OCR = Settings(ocr_enabled=True)
needs_ocr = pytest.mark.skipif(not ocr_available(), reason="tesseract not installed")


def read(path, settings=NO_OCR):
    return extract(path.read_bytes(), settings)


def test_sample1_digital_header_lines_and_wrapped_description():
    r = read(SAMPLES / "sample_1_digital.pdf")
    p = r.po
    assert (r.method, r.readable) == ("text_layer", True)
    assert (p.po_number, p.po_date, p.vendor_name) == ("PO-2026-001", date(2026, 11, 15), "ABC Industries")
    assert p.document_total == D("254200.00") and len(p.line_items) == 5
    wrapped = p.line_items[3]
    assert wrapped.sku == "MC-027"
    assert wrapped.description == "Coffee Body Scrub with Arabica Extract and Walnut Shell 250g"
    assert (wrapped.quantity, wrapped.unit_price, wrapped.line_total) == (D("150"), D("210.00"), D("31500.00"))
    assert p.line_items[4].unit_price == D("245.50")
    assert sum(li.line_total for li in p.line_items) == p.document_total


def test_sample2_reads_printed_total_and_split_currency_tokens():
    p = read(SAMPLES / "sample_2_mismatch.pdf").po
    assert p.po_number == "PO-2026-003" and p.po_date == date(2026, 11, 20)   # "P.O. #", "20.11.2026"
    assert p.vendor_name == "XYZ Cosmetics LLP"
    assert p.document_total == D("142500.00")                                  # printed, wrong, kept as-is
    assert sum(li.line_total for li in p.line_items) == D("124500.00")         # "INR 60,000.00" split tokens


def test_sample3_same_po_number_different_date_format():
    p = read(SAMPLES / "sample_3_resent.pdf").po
    assert p.po_number == "PO-2026-001" and p.po_date == date(2026, 11, 15)   # "15 Nov 2026"


def test_sample4_garbled_text_layer_is_refused_without_ocr():
    r = read(SAMPLES / "sample_4_garbled.pdf")
    assert (r.method, r.readable, r.verdict, r.po) == ("manual", False, "garbled", None)
    assert "scrambled" in r.message
    assert r.quality[0]["chars"] > 200  # plenty of text by volume - but nonsense


@needs_ocr
def test_sample4_ocr_new_template_triple_verified():
    r = read(SAMPLES / "sample_4_garbled.pdf", WITH_OCR)
    p = r.po
    assert r.method == "ocr"
    assert (p.po_number, p.po_date, p.vendor_name) == ("PO-2026-005", date(2026, 11, 22), "Green Leaf Naturals")
    assert [li.sku for li in p.line_items] == ["HY-305", "HY-311", "MC-042", "HY-320"]
    assert p.line_items[2].quantity == D("1200")                               # "1,200"
    assert p.document_total == D("191400.00")                                  # "Grand Total Rs. 1,91,400.00"
    assert p.amount_in_words_value == D("191400.00")                           # independent checksum agrees
    assert sum(li.line_total for li in p.line_items) == p.document_total


@needs_ocr
def test_tilted_faint_scan_is_deskewed_and_numbers_verified():
    r = read(FIXTURES / "scanned_tilted.pdf", WITH_OCR)
    p = r.po
    assert r.method == "ocr" and abs(r.quality[0]["ocr"]["skew_corrected_deg"] + 1.5) < 0.3
    assert len(p.line_items) == 5 and p.document_total == D("254200.00")
    assert all(abs(li.quantity * li.unit_price - li.line_total) <= 1 for li in p.line_items)
    assert not any(f.endswith(("quantity", "unit_price", "line_total")) for f in p.low_confidence)


def test_scan_without_ocr_is_manual_entry():
    r = read(FIXTURES / "scanned_tilted.pdf")
    assert (r.method, r.verdict, r.po) == ("manual", "no_text", None)


def test_variant_template_labels_columns_and_traps():
    p = read(FIXTURES / "variant_template.pdf").po
    assert (p.po_number, p.po_date) == ("GV/PO/2026/0042", date(2026, 12, 3))    # "Order No.", "Dated:"
    assert p.vendor_name == "Shree Labels Pvt. Ltd."   # not the "Supplier copy - ..." subtitle
    assert len(p.line_items) == 4                       # "Total Care ..." product didn't end the table
    assert p.line_items[1].description.endswith("tamper-evident varnish")      # 3-line wrap
    assert p.line_items[0].unit_price == D("0.75")
    assert p.document_total == D("44000.00")            # Grand Total preferred over Sub Total; "/-" stripped
    assert p.amount_in_words_value == D("44000")


def test_multi_page_table_with_repeated_header():
    p = read(FIXTURES / "multi_page.pdf").po
    assert p.po_number == "PO-2026-777" and len(p.line_items) == 40
    assert sum(li.line_total for li in p.line_items) == p.document_total


def test_readable_but_not_a_po():
    r = read(FIXTURES / "not_a_po.pdf")
    assert (r.readable, r.verdict) == (False, "not_po")


def test_corrupt_pdf_raises_friendly_error():
    with pytest.raises(UnreadablePdf):
        read(FIXTURES / "corrupt.pdf")
