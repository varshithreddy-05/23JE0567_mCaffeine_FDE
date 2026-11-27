"""Parse an Indian "amount in words" line into a Decimal.

    "Rupees One Lakh Ninety-One Thousand Four Hundred Only" -> 191400

Why this exists: many Indian POs print the total twice - in figures and in
words. The words are an independent copy of the number, written by a
different code path in the vendor's ERP and rendered as letters rather than
digits. OCR mistakes on digits (1,91,400 read as 1,97,400) almost never also
produce the matching words, so comparing the two is a cheap checksum that
the document carries for free.
"""
from __future__ import annotations

import re
from decimal import Decimal

_UNITS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13,
    "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
    "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40, "fourty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}
_SCALES = {
    "hundred": 100, "thousand": 1_000, "lakh": 100_000, "lakhs": 100_000, "lac": 100_000,
    "lacs": 100_000, "crore": 10_000_000, "crores": 10_000_000, "million": 1_000_000,
    "billion": 1_000_000_000,
}
_NOISE = {"rupees", "rupee", "rs", "inr", "only", "and", "amount", "in", "words", "total", "of"}


def _words_to_int(tokens: list[str]) -> int | None:
    total, current, seen = 0, 0, False
    for t in tokens:
        if t in _UNITS:
            current += _UNITS[t]
            seen = True
        elif t == "hundred":
            current = (current or 1) * 100
            seen = True
        elif t in _SCALES:
            total += (current or 1) * _SCALES[t]
            current = 0
            seen = True
        elif t in _NOISE:
            continue
        else:
            return None  # an unknown word means we are not reading a number
    return total + current if seen else None


def parse_amount_in_words(text: str | None) -> Decimal | None:
    if not text:
        return None
    s = text.lower()
    s = re.sub(r"amount\s+in\s+words\s*[:\-]?", " ", s)
    s = re.sub(r"[^a-z\s\-]", " ", s).replace("-", " ")
    # split rupees / paise:  "... rupees and fifty paise only"
    paise_part = None
    if m := re.search(r"\bpais[ae]\b", s):
        cut = s.rfind(" and ", 0, m.start())  # the LAST "and" before "paise"
        if cut != -1:
            s, paise_part = s[:cut], s[cut + 5:m.start()]
    rupees = _words_to_int(s.split())
    if rupees is None:
        return None
    value = Decimal(rupees)
    if paise_part:
        p = _words_to_int(paise_part.split())
        if p is not None and p < 100:
            value += Decimal(p) / 100
    return value.quantize(Decimal("0.01"))
