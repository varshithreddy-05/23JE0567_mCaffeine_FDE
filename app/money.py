"""Money and quantity parsing. Decimal end to end, never float.

The brief requires `₹1,24,500.00`, `Rs. 124500`, `INR 1,24,500` and `124,500`
to parse to the same value. Real documents add more: `Rs 1,91,400.00/-`,
trailing `Only`, and - when the text came from OCR - letters that look like
digits (`1,2O,5OO`). OCR repairs are opt-in and reported, never silent.
"""
from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

PAISA = Decimal("0.01")
PRICE_STEP = Decimal("0.0001")   # unit prices of labels/cartons can be fractions of a paisa
QTY_STEP = Decimal("0.001")      # raw materials are bought in kg/litres

_CURRENCY = re.compile(r"(?i)^\s*(?:₹|rs\.?|inr|rupees)\s*")
_TRAILERS = re.compile(r"(?i)\s*(?:/-|-/|only|\(?inr\)?|\.-)\s*$")
_OCR_RUPEE = re.compile(r"^[%&=?¥€$#*~<>`'\"]+(?=\d)")
_NUMBER = re.compile(r"^[+-]?(?:\d{1,3}(?:,\d{2,3})+|\d+)(?:\.\d+)?$")
# Characters OCR commonly confuses with digits, used only in numeric context.
_OCR_DIGIT_MAP = str.maketrans({"O": "0", "o": "0", "D": "0", "Q": "0", "l": "1", "I": "1", "|": "1",
                                "i": "1", "S": "5", "s": "5", "B": "8", "Z": "2", "z": "2", "g": "9"})


def _strip_decorations(text: str) -> str:
    s = text.strip().replace(" ", " ")
    # Strip currency markers and trailers repeatedly: "INR ₹ 1,200.00 /- Only"
    prev = None
    while prev != s:
        prev = s
        s = _CURRENCY.sub("", s)
        s = _TRAILERS.sub("", s)
    s = s.replace(" ", "")
    if s.startswith("(") and s.endswith(")"):  # accounting negative
        s = "-" + s[1:-1]
    return s


def parse_decimal(text: str | None, *, ocr: bool = False) -> tuple[Decimal | None, bool]:
    """Parse a money/quantity string. Returns (value, was_ocr_repaired).

    Strict about shape: `12,34,5` or `1.2.3` are rejected rather than guessed.
    """
    if text is None:
        return None, False
    if isinstance(text, (int, Decimal)):
        return Decimal(text), False
    s = _strip_decorations(str(text))
    if not s:
        return None, False
    repaired = False
    if ocr and not _NUMBER.match(s) and _OCR_RUPEE.match(s):
        # Tesseract's English model has no ₹ glyph: it reads "₹95.00" as "%95.00", "&95.00", "=95.00"...
        s, repaired = _OCR_RUPEE.sub("", s), True
    if ocr and not _NUMBER.match(s):
        alnum = [c for c in s if c.isalnum()]  # separators (, .) don't count either way
        digits = sum(c.isdigit() for c in alnum)
        if digits and digits / len(alnum) >= 0.5:  # at least half real digits -> plausible OCR slip
            fixed = s.translate(_OCR_DIGIT_MAP)
            if _NUMBER.match(fixed):
                s, repaired = fixed, True
    if not _NUMBER.match(s):
        return None, False
    try:
        return Decimal(s.replace(",", "")), repaired
    except InvalidOperation:
        return None, False


def parse_money(text: str | None, *, ocr: bool = False) -> Decimal | None:
    return parse_decimal(text, ocr=ocr)[0]


def looks_numeric(text: str) -> bool:
    """True for tokens like `500`, `₹1,20,000.00`, `INR`-stripped values. Not for `50ml`."""
    return parse_money(text) is not None


def q_money(v: Decimal | None) -> Decimal | None:
    return None if v is None else v.quantize(PAISA, rounding=ROUND_HALF_UP)


def q_price(v: Decimal | None) -> Decimal | None:
    if v is None:
        return None
    # keep 2dp for normal prices, up to 4dp only when the document actually had them
    q = v.quantize(PRICE_STEP, rounding=ROUND_HALF_UP)
    return q if q != q.quantize(PAISA) else q.quantize(PAISA)


def q_qty(v: Decimal | None) -> Decimal | None:
    if v is None:
        return None
    q = v.quantize(QTY_STEP, rounding=ROUND_HALF_UP)
    return q.quantize(Decimal(1)) if q == q.to_integral_value() else q.normalize()


def to_str(v: Decimal | None) -> str | None:
    """Money crosses the wire as a decimal string so no float ever touches a rupee."""
    return None if v is None else format(v, "f")


def format_inr(v: Decimal | None) -> str:
    """₹1,24,500.00 - Indian digit grouping (used in user-facing messages)."""
    if v is None:
        return "—"
    v = q_money(v)
    sign = "-" if v < 0 else ""
    whole, frac = format(abs(v), "f").split(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ",".join(groups + [tail])
    return f"{sign}₹{whole}.{frac}"
