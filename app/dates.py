"""Date parsing. Day-month-year is assumed (Indian business convention).

Accepts 15-11-2026, 15/11/2026, 15.11.2026, 15 Nov 2026, 15-Nov-26,
November 15, 2026 and ISO 2026-11-15. Impossible dates (31-02-2026) are
rejected instead of being rolled over.
"""
from __future__ import annotations

import re
from datetime import date

_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}

_ISO = re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$")
_DMY = re.compile(r"^(\d{1,2})\s*[-/.]\s*(\d{1,2})\s*[-/.]\s*(\d{2}|\d{4})$")
_D_MON_Y = re.compile(r"^(\d{1,2})(?:st|nd|rd|th)?[\s\-/.,]*([A-Za-z]{3,9})\.?[\s\-/.,]*(\d{2}|\d{4})$")
_MON_D_Y = re.compile(r"^([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})$")


def _year(y: str) -> int:
    n = int(y)
    return 2000 + n if len(y) == 2 else n


def _month(name: str) -> int | None:
    key = name.lower()[:3]
    if key == "sep" or key in _MONTHS:
        return _MONTHS.get(key)
    return None


def _make(y: int, m: int | None, d: int) -> date | None:
    if m is None:
        return None
    try:
        return date(y, m, d)
    except ValueError:
        return None


def parse_date(text: str | None) -> date | None:
    if not text:
        return None
    s = str(text).strip().rstrip(".,")
    if m := _ISO.match(s):
        return _make(int(m[1]), int(m[2]), int(m[3]))
    if m := _DMY.match(s):
        return _make(_year(m[3]), int(m[2]), int(m[1]))
    if m := _D_MON_Y.match(s):
        return _make(_year(m[3]), _month(m[2]), int(m[1]))
    if m := _MON_D_Y.match(s):
        return _make(int(m[3]), _month(m[1]), int(m[2]))
    return None


# Used by the parser to pull a date out of a longer string ("Date: 15 Nov 2026 Ref ...").
DATE_IN_TEXT = re.compile(
    r"(\d{4}[-/.]\d{1,2}[-/.]\d{1,2}"
    r"|\d{1,2}\s*[-/.]\s*\d{1,2}\s*[-/.]\s*(?:\d{4}|\d{2})"
    r"|\d{1,2}(?:st|nd|rd|th)?[\s\-/.,]*[A-Za-z]{3,9}\.?[\s\-/.,]*(?:\d{4}|\d{2})"
    r"|[A-Za-z]{3,9}\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4})"
)


def find_date(text: str) -> date | None:
    for m in DATE_IN_TEXT.finditer(text or ""):
        if d := parse_date(m.group(0)):
            return d
    return None


def display(d: date | None) -> str:
    return d.strftime("%d-%m-%Y") if d else ""
