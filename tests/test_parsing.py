"""Pure parsing units: money, dates, amount-in-words, text quality, checks."""
from __future__ import annotations

from datetime import date
from decimal import Decimal as D

import pytest

from app.checks import LineDraft, PODraft, run_checks
from app.dates import parse_date
from app.extraction.amount_words import parse_amount_in_words
from app.extraction.quality import assess_page
from app.money import format_inr, parse_decimal, parse_money
from app.services import po_number_key, vendor_key


# --- money: the brief's four spellings must be one value -------------------
@pytest.mark.parametrize("text", ["₹1,24,500.00", "Rs. 124500", "INR 1,24,500", "124,500", "Rs 1,24,500.00/-",
                                  "INR ₹ 124500.00 Only", " ₹ 1,24,500 "])
def test_money_variants_are_equal(text):
    assert parse_money(text) == D("124500")


@pytest.mark.parametrize("text", ["", "abc", "12,34,5", "1.2.3", "₹", "50ml", "SPF50", "1,2345"])
def test_money_rejects_garbage(text):
    assert parse_money(text) is None


def test_ocr_repairs_are_opt_in_and_reported():
    assert parse_money("1,2O,5OO") is None                 # text layer: never guess
    assert parse_decimal("1,2O,5OO", ocr=True) == (D("120500"), True)
    assert parse_decimal("%95.00", ocr=True) == (D("95.00"), True)  # ₹ misread as %
    assert parse_decimal("MC-001", ocr=True) == (None, False)        # codes are not numbers


def test_format_inr_indian_grouping():
    assert format_inr(D("124500")) == "₹1,24,500.00"
    assert format_inr(D("2137080.2")) == "₹21,37,080.20"
    assert format_inr(D("950")) == "₹950.00"


# --- dates: day-month-year, impossible dates rejected ----------------------
@pytest.mark.parametrize("text", ["15-11-2026", "15/11/2026", "15.11.2026", "15 Nov 2026", "15-Nov-26",
                                  "15th November 2026", "November 15, 2026", "2026-11-15"])
def test_date_variants(text):
    assert parse_date(text) == date(2026, 11, 15)


@pytest.mark.parametrize("text", ["31-02-2026", "15-13-2026", "yesterday", "2026"])
def test_bad_dates(text):
    assert parse_date(text) is None


def test_dates_are_day_first():
    assert parse_date("03/12/2026") == date(2026, 12, 3)


# --- amount in words (Indian numbering) ------------------------------------
@pytest.mark.parametrize("text,value", [
    ("Rupees One Lakh Ninety-One Thousand Four Hundred Only", "191400"),
    ("Rupees Forty Four Thousand Only", "44000"),
    ("Two Lakh Fifty Four Thousand Two Hundred Rupees and Fifty Paise Only", "254200.50"),
    ("One Crore Five Lakh Only", "10500000"),
    ("Rupees One Hundred and Five Only", "105"),
])
def test_amount_in_words(text, value):
    assert parse_amount_in_words(text) == D(value)


def test_amount_in_words_rejects_non_numbers():
    assert parse_amount_in_words("Rupees Banana Only") is None


# --- text-layer quality ----------------------------------------------------
def test_garbled_text_is_detected_by_content_not_length():
    garbage = "×¸÷ ¿«°×¦¶ U«¿¦®¸÷¿°§¯ ×C±¿§¨°¤¤¦ ¶÷¯°·¨¨¸ «¬¬Y¶ " * 8
    q = assess_page(garbage, 0, has_images=True)
    assert q.chars > 200 and q.verdict == "garbled"


def test_empty_page_is_a_scan():
    assert assess_page("  ", 0, has_images=True).verdict == "no_text"


def test_clean_text_is_ok():
    text = "PURCHASE ORDER PO Number : PO-2026-001 Vendor : ABC Industries Qty Unit Price Amount PO TOTAL"
    assert assess_page(text, 0, has_images=False).verdict == "ok"


# --- normalisation used for duplicate detection ----------------------------
def test_po_number_key_catches_formatting_variants():
    assert po_number_key("PO-2026-001") == po_number_key("po 2026 001") == po_number_key("PO–2026–001")
    assert po_number_key("PO-2026-001") != po_number_key("PO-2026-010")


def test_vendor_key():
    assert vendor_key("Shree Labels Pvt. Ltd.") == vendor_key("SHREE LABELS PRIVATE LIMITED")


# --- checks ------------------------------------------------------------------
def _po(total="124500", lines=None):
    lines = lines if lines is not None else [
        LineDraft("MC-001", "Body Wash", D("500"), D("120"), D("60000")),
        LineDraft("MC-014", "Scrub", D("300"), D("95"), D("28500")),
        LineDraft("HY-203", "Sunscreen", D("200"), D("180"), D("36000"))]
    return PODraft("PO-1", date(2026, 11, 15), "ABC", D(total), lines)


def test_sample2_mismatch_is_flagged():
    r = run_checks(_po(total="142500"))
    assert not r.ok_to_submit and r.totals_match is False and r.calculated_total == D("124500")
    issue = next(i for i in r.issues if i.code == "po_math")
    assert issue.field == "document_total" and "₹1,24,500.00" in issue.message and "₹1,42,500.00" in issue.message


def test_tolerance_is_one_rupee():
    assert run_checks(_po(total="124501.00")).ok_to_submit
    assert not run_checks(_po(total="124501.01")).ok_to_submit


def test_line_math():
    r = run_checks(_po(total="60000", lines=[LineDraft("A", "x", D("500"), D("120"), D("6000"))]))
    assert any(i.code == "line_math" and i.field == "line_items.0.line_total" for i in r.issues)


def test_no_lines_is_not_silently_passed():
    r = run_checks(_po(lines=[]))
    assert r.totals_match is None and not r.line_items_checked
    assert any(i.code == "line_items_not_checked" and i.severity == "warning" for i in r.issues)


def test_required_and_positive():
    r = run_checks(PODraft(None, None, " ", None, [LineDraft("A", "x", D("0"), D("-5"), D("0"))]))
    codes = {(i.field, i.code) for i in r.issues}
    assert {("po_number", "required"), ("po_date", "required"), ("vendor_name", "required"),
            ("document_total", "required"), ("line_items.0.quantity", "not_positive"),
            ("line_items.0.unit_price", "not_positive")} <= codes


def test_amount_in_words_mismatch_warns():
    r = run_checks(_po(), amount_in_words=D("142500"))
    assert any(i.code == "amount_in_words_mismatch" and i.severity == "warning" for i in r.issues)
