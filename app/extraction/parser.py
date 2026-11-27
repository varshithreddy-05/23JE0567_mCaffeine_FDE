"""Template-agnostic PO parser working on positioned words.

No per-vendor templates. The parser uses the two things every PO layout
shares, whatever it looks like:

* Header fields are a LABEL followed by a VALUE - either on the same line
  (`PO Number : PO-2026-001`) or directly underneath in the same box
  (sample 4's grid: `Purchase Order No.` above `PO-2026-005`).
* Line items sit under a header row. Column positions come from that header
  row; each word is assigned to a column by horizontal overlap *and by type*
  (a word like `Extract` can never land in the Qty column, however close it
  is). A row starts at a line that has an SKU / Sr. value; lines without
  one are wrapped descriptions and are joined to the row above.

If no header row is found, a right-anchored regex (`... qty price amount`
at the end of a line) is the fallback. Nothing is ever invented: a value
the parser can't find stays empty for the user to fill in.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from ..dates import find_date
from ..money import parse_decimal, q_money, q_price, q_qty
from .amount_words import parse_amount_in_words
from .words import Line, Segment, Word, x_overlap

LOW_CONFIDENCE = 70.0  # OCR word confidence below this is flagged for review

# ---------------------------------------------------------------- labels ---
_PO_NUMBER = re.compile(
    r"(?i)(?<![A-Za-z])(?:purchase\s*order|p\s*\.?\s*o\s*\.?|order)\s*"
    r"(?:number|num\.?|no\s*\.?|#|ref(?:erence)?(?:\s*no\.?)?)(?![A-Za-z])\s*[:#.\-]*\s*")
_DATE = re.compile(
    r"(?i)(?<![A-Za-z])(?:(?:purchase\s*order|p\s*\.?\s*o\s*\.?|order|document|issue)\s*)?dated?(?![A-Za-z])\s*[:.\-]*\s*")
_DATE_EXCLUDE = re.compile(r"(?i)(delivery|due|expiry|ship(?:ping)?|dispatch|valid(?:ity)?)\s*$")
_VENDOR = re.compile(
    r"(?i)(?<![A-Za-z])(?:(?:vendor|supplier|seller)(?:\s*(?:name|details))?|bill\s*from|m\s*/\s*s\.?)(?![A-Za-z])\s*[:.\-]*\s*")
_STOP = re.compile(
    r"(?i)(?<![A-Za-z])(?:delivery|deliver\s*to|ship\s*to|payment|gstin|currency|address|phone|email|pan|"
    r"p\s*\.?\s*o\s*\.?\s*date|order\s*date|date)(?![A-Za-z])")
_TOTALS = [
    (3, re.compile(r"(?i)\bgrand\s*total\b")),
    (3, re.compile(r"(?i)\bp\s*\.?\s*o\s*\.?\s*total\b")),
    (3, re.compile(r"(?i)\btotal\s*(?:po\s*)?(?:amount|value|payable)\b")),
    (3, re.compile(r"(?i)\bnet\s*(?:total|amount|payable)\b")),
    (3, re.compile(r"(?i)\bamount\s*payable\b")),
    (1, re.compile(r"(?i)\bsub\s*-?\s*total\b")),  # before plain "total": first match wins per line
    (2, re.compile(r"(?i)\btotal\b(?!\s*(?:qty|quantity|items|units|nos))")),
]
_WORDS_LINE = re.compile(r"(?i)\b(?:amount\s*in\s*words|in\s*words|rupees\b.*\bonly)\b")
_TABLE_END = re.compile(r"(?i)^\s*(?:terms|notes?|remarks|authori[sz]ed|for\s+pep|signature|declaration)\b")
_PO_VALUE = re.compile(r"^[A-Z0-9][A-Z0-9\-/_.]{2,39}$", re.IGNORECASE)
_CURRENCY_TOKEN = re.compile(r"(?i)^(?:₹|rs\.?|inr|rupees)$")

_COLUMN_ROLES: list[tuple[str, re.Pattern]] = [(r, re.compile(p)) for r, p in [
    ("sr", r"sr\.?\s*no\.?|s\.?\s*no\.?|sl\.?\s*no\.?|sr\.?|#|no\.?"),
    ("sku", r"sku|item\s*code|product\s*code|material\s*code|code|part\s*no\.?|item\s*no\.?|article"),
    ("desc", r"item\s*description|description|particulars|product\s*name|item\s*name|product|item|material|goods"),
    ("qty", r"qty\.?|quantity|qnty\.?"),
    ("price", r"unit\s*price|unit\s*rate|price\s*per\s*unit|rate\s*per\s*unit|rate|price|unit\s*cost"),
    ("amount", r"line\s*total|total\s*amount|net\s*amount|line\s*amount|amount|amt\.?|value|total"),
    ("other", r"hsn(?:\s*/\s*sac)?|sac|gst\s*%?|tax\s*%?|cgst|sgst|igst|disc\.?\s*%?|discount|uom|unit|units"),
]]
_NUMERIC_ONLY = {"qty", "price", "amount", "sr"}


# ---------------------------------------------------------------- result ---
@dataclass
class ParsedLine:
    sku: str | None = None
    description: str | None = None
    quantity: Decimal | None = None
    unit_price: Decimal | None = None
    line_total: Decimal | None = None
    low_confidence: set[str] = field(default_factory=set)


@dataclass
class ParsedPO:
    po_number: str | None = None
    po_date: date | None = None
    vendor_name: str | None = None
    document_total: Decimal | None = None
    line_items: list[ParsedLine] = field(default_factory=list)
    amount_in_words_text: str | None = None
    amount_in_words_value: Decimal | None = None
    table_strategy: str = "none"  # header_columns | regex | none
    low_confidence: set[str] = field(default_factory=set)  # field paths for the UI to flag
    notes: list[str] = field(default_factory=list)


# --------------------------------------------------------------- helpers ---
def _num(word_or_text, ocr: bool) -> tuple[Decimal | None, bool]:
    # OCR digit repair (O->0, l->1 ...) only ever applies to words that came from OCR.
    if isinstance(word_or_text, Word):
        return parse_decimal(word_or_text.text, ocr=word_or_text.conf is not None)
    return parse_decimal(word_or_text, ocr=ocr)


def _is_label(text: str) -> bool:
    return any(p.search(text) for p in (_PO_NUMBER, _VENDOR)) or bool(_STOP.match(text.strip()))


def _cut_at_stop(value: str) -> str:
    m = _STOP.search(value)
    return value[:m.start()].strip(" :-,") if m and m.start() > 0 else value.strip(" :-,")


def _segment_below(lines: list[Line], idx: int, seg: Segment, max_lines: int = 3) -> Segment | None:
    """The value written under a label in the same box/column (boxed-grid templates)."""
    line = lines[idx]
    for nxt in lines[idx + 1: idx + 1 + max_lines]:
        if nxt.page != line.page or nxt.top - seg.bottom > 3.2 * line.height:
            return None
        for cand in nxt.segments:
            aligned = abs(cand.x0 - seg.x0) <= 20 or x_overlap(cand.x0, cand.x1, seg.x0, seg.x1) > 0.5 * min(
                cand.x1 - cand.x0, seg.x1 - seg.x0)
            if aligned and not _is_label(cand.text):
                return cand
    return None


def _label_value(lines: list[Line], pattern: re.Pattern, *, exclude: re.Pattern | None = None,
                 limit: int | None = None, inline_needs_separator: bool = False):
    """Yield (value_text, source_segment) candidates for a label, top to bottom.

    inline_needs_separator: "Supplier: Shree Labels" is a label+value, but the
    subtitle "Supplier copy - Purchase Order" is not - words right after a bare
    label only count as its value when a ':' or '-' separates them.
    """
    for i, line in enumerate(lines[:limit]):
        for j, seg in enumerate(line.segments):
            for m in pattern.finditer(seg.text):
                if exclude and exclude.search(seg.text[:m.start()]):
                    continue
                inline = _cut_at_stop(seg.text[m.end():])
                if inline:
                    if inline_needs_separator and not re.search(r"[:\-]\s*$", m.group(0)):
                        continue
                    yield inline, seg
                    continue
                if j + 1 < len(line.segments) and not _is_label(line.segments[j + 1].text):
                    yield line.segments[j + 1].text.strip(" :-"), line.segments[j + 1]
                below = _segment_below(lines, i, seg)
                if below:
                    yield below.text.strip(" :-"), below


def _flag(seg: Segment, path: str, out: set[str]) -> None:
    c = seg.min_conf
    if c is not None and c < LOW_CONFIDENCE:
        out.add(path)


# ---------------------------------------------------------------- header ---
def _parse_header(lines: list[Line], limit: int | None, po: ParsedPO) -> None:
    for value, seg in _label_value(lines, _PO_NUMBER, limit=limit):
        token = value.split()[0].strip(".,;:") if value.split() else ""
        if _PO_VALUE.match(token) and any(c.isdigit() for c in token):
            po.po_number = token
            _flag(seg, "po_number", po.low_confidence)
            break
    for value, seg in _label_value(lines, _DATE, exclude=_DATE_EXCLUDE, limit=limit):
        if d := find_date(value):
            po.po_date = d
            _flag(seg, "po_date", po.low_confidence)
            break
    for value, seg in _label_value(lines, _VENDOR, limit=limit, inline_needs_separator=True):
        name = value.strip(" :-,")
        if sum(c.isalpha() for c in name) >= 2:
            po.vendor_name = name
            _flag(seg, "vendor_name", po.low_confidence)
            break


def _parse_total(lines: list[Line], start: int, po: ParsedPO, ocr: bool) -> None:
    best = None  # (priority, line_index, value, words)
    for i in range(start, len(lines)):
        line = lines[i]
        for prio, pat in _TOTALS:
            m = pat.search(line.text)
            if not m:
                continue
            label_x = _x_of_char(line, m.end())
            nums = [(w, _num(w, ocr)) for w in line.words if w.x0 >= label_x - 1]
            nums = [(w, v) for w, (v, _) in nums if v is not None]
            if nums:
                w, v = nums[-1]  # right-most money on the line
                if best is None or (prio, i) > (best[0], best[1]):
                    best = (prio, i, v, w)
            break
    if best:
        po.document_total = q_money(best[2])
        w = best[3]
        if w.conf is not None and w.conf < LOW_CONFIDENCE:
            po.low_confidence.add("document_total")
        if ocr and parse_decimal(w.text)[0] is None:  # needed an OCR repair
            po.low_confidence.add("document_total")


def _x_of_char(line: Line, char_index: int) -> float:
    """x coordinate in the line at a character offset of line.text."""
    pos = 0
    for w in line.words:
        if pos + len(w.text) >= char_index:
            return w.x0
        pos += len(w.text) + 1
    return line.words[-1].x1


def _parse_amount_in_words(lines: list[Line], po: ParsedPO) -> None:
    for line in lines:
        for seg in line.segments:
            if _WORDS_LINE.search(seg.text):
                text = re.split(r"(?i)\bonly\b", seg.text)[0] + " only"
                value = parse_amount_in_words(text)
                if value:
                    po.amount_in_words_text = re.sub(r"(?i)^\s*amount\s*in\s*words\s*[:\-]?\s*", "", seg.text).strip()
                    po.amount_in_words_value = value
                    return


# ----------------------------------------------------------------- table ---
@dataclass
class _Col:
    role: str
    x0: float
    x1: float


def _classify_header(text: str) -> str | None:
    t = re.sub(r"\((?:rs\.?|₹|inr)\)|\b(?:in\s+)?(?:rs\.?|inr)\b|₹", " ", text.lower())
    t = re.sub(r"\s+", " ", t).strip(" .:-")
    for role, pat in _COLUMN_ROLES:
        if pat.fullmatch(t):
            return role
    return None


def _header_columns(line: Line) -> list[_Col]:
    cols: list[_Col] = []
    for seg in line.segments:
        words, i = seg.words, 0
        while i < len(words):
            for n in (3, 2, 1):  # longest phrase first: "Unit Price" before "Unit"
                chunk = words[i:i + n]
                if len(chunk) == n and (role := _classify_header(" ".join(w.text for w in chunk))):
                    cols.append(_Col(role, chunk[0].x0, chunk[-1].x1))
                    i += n
                    break
            else:
                i += 1
    return cols


def _is_header_line(cols: list[_Col]) -> bool:
    roles = {c.role for c in cols}
    core = roles & {"sku", "desc", "qty", "price", "amount"}
    return len(core) >= 3 and bool(roles & {"qty", "amount"}) and bool(roles & {"sku", "desc"})


def _assign(word: Word, cols: list[_Col], is_numeric: bool) -> _Col | None:
    def score(c: _Col):
        ov = x_overlap(word.x0, word.x1, c.x0 - 4, c.x1 + 4)
        dist = 0.0 if ov else min(abs(word.x0 - c.x1), abs(word.x1 - c.x0))
        return (-ov, dist)
    for c in sorted(cols, key=score):
        if c.role in _NUMERIC_ONLY and not is_numeric:
            continue  # type-aware: text never lands in Qty / Rate / Amount / Sr.
        if c.role == "other" and score(c)[0] == 0:
            continue  # only claim words that sit squarely under an ignored column
        return c
    return None


def _merge_currency(words: list[Word]) -> list[Word]:
    """Drop standalone currency tokens ('INR', 'Rs.') that sit right before a number."""
    out = []
    for i, w in enumerate(words):
        nxt = words[i + 1] if i + 1 < len(words) else None
        if _CURRENCY_TOKEN.match(w.text) and nxt is not None and nxt.x0 - w.x1 < 8:
            continue
        out.append(w)
    return out


def _parse_table_columns(lines: list[Line], header_idx: int, cols: list[_Col], po: ParsedPO, ocr: bool) -> int:
    """Parse rows under a header line. Returns index of the first line after the table."""
    roles = {c.role for c in cols}
    anchor_roles = {"sku", "sr"} & roles or {"amount"}
    rows: list[tuple[ParsedLine, list[str]]] = []
    last_bottom = lines[header_idx].bottom
    i = header_idx + 1
    while i < len(lines):
        line = lines[i]
        if _WORDS_LINE.search(line.text) or _TABLE_END.match(line.text):
            break
        cells = _header_columns(line)
        if _is_header_line(cells):  # header repeated on a new page
            cols = cells
            last_bottom = line.bottom
            i += 1
            continue
        if line.page == lines[i - 1].page and line.top - last_bottom > 4 * line.height:
            break  # big vertical gap: we have left the table
        bucket: dict[str, list[Word]] = {}
        for w in _merge_currency(line.words):
            numeric = _num(w, ocr)[0] is not None
            col = _assign(w, cols, numeric)
            if col:
                bucket.setdefault(col.role, []).append(w)
        starts_row = any(r in bucket for r in anchor_roles)
        # "PO TOTAL : ..." ends the table - but a product called "Total Care Shampoo"
        # on a row with its own SKU must not, so only non-row lines can terminate.
        if not starts_row and any(p.search(line.text) for _, p in _TOTALS):
            break
        if starts_row or not rows:
            if not starts_row and not bucket.get("desc"):
                i += 1
                continue
            rows.append((ParsedLine(), []))
        row, desc_parts = rows[-1]
        if "sku" in bucket and not row.sku:
            row.sku = " ".join(w.text for w in bucket["sku"])
            _flag(Segment(bucket["sku"]), "sku", row.low_confidence)
            if any(w.conf is not None for w in bucket["sku"]) and row.sku != row.sku.upper():
                row.sku = row.sku.upper()  # OCR case slip: "Mc-042" -> "MC-042"; flag it, don't hide it
                row.low_confidence.add("sku")
        if "desc" in bucket:
            desc_parts.extend(w.text for w in bucket["desc"])
            _flag(Segment(bucket["desc"]), "description", row.low_confidence)
        for role, attr, quant in (("qty", "quantity", q_qty), ("price", "unit_price", q_price),
                                  ("amount", "line_total", q_money)):
            if role in bucket and getattr(row, attr) is None:
                w = bucket[role][-1]
                value, repaired = _num(w, ocr)
                setattr(row, attr, quant(value))
                if repaired or (w.conf is not None and w.conf < LOW_CONFIDENCE):
                    row.low_confidence.add(attr)
        last_bottom = line.bottom
        i += 1
    for row, desc_parts in rows:
        row.description = " ".join(desc_parts) or None
        if any(v is not None for v in (row.quantity, row.unit_price, row.line_total)) or row.sku:
            po.line_items.append(row)
    for n, row in enumerate(po.line_items):
        po.low_confidence.update(f"line_items.{n}.{f}" for f in row.low_confidence)
    return i


_ROW_REGEX = re.compile(
    r"^(?:\d{1,3}\s+)?(?P<sku>[A-Z]{1,6}[-/]?\d{1,8}[A-Z0-9\-]*)\s+(?P<desc>.+?)\s+"
    r"(?P<qty>\d[\d,]*(?:\.\d+)?)\s+(?:₹|Rs\.?|INR)?\s*(?P<price>₹?\d[\d,]*(?:\.\d+)?)\s+"
    r"(?:₹|Rs\.?|INR)?\s*(?P<amt>₹?\d[\d,]*(?:\.\d+)?)$")


def _parse_table_regex(lines: list[Line], po: ParsedPO, ocr: bool) -> None:
    current = None
    for line in lines:
        if any(p.search(line.text) for _, p in _TOTALS):
            break
        m = _ROW_REGEX.match(line.text.strip())
        if m:
            current = ParsedLine(
                sku=m["sku"], description=m["desc"],
                quantity=q_qty(_num(m["qty"], ocr)[0]), unit_price=q_price(_num(m["price"], ocr)[0]),
                line_total=q_money(_num(m["amt"], ocr)[0]))
            po.line_items.append(current)
        elif current and not any(_num(w, ocr)[0] is not None for w in line.words) and len(line.text) < 80:
            current.description = f"{current.description} {line.text.strip()}"
        else:
            current = None


# ------------------------------------------------------------------ main ---
def parse(lines: list[Line], *, ocr: bool = False) -> ParsedPO:
    po = ParsedPO()
    header_idx, cols = None, []
    for i, line in enumerate(lines):
        c = _header_columns(line)
        if _is_header_line(c):
            header_idx, cols = i, c
            break

    _parse_header(lines, header_idx, po)
    if header_idx is not None:
        _parse_table_columns(lines, header_idx, cols, po, ocr)
        po.table_strategy = "header_columns"
    if not po.line_items:
        _parse_table_regex(lines, po, ocr)
        if po.line_items:
            po.table_strategy = "regex"
    _parse_total(lines, header_idx or 0, po, ocr)
    _parse_amount_in_words(lines, po)

    if po.table_strategy == "none":
        po.notes.append("No line-item table was recognised.")
    if ocr:
        _confirm_by_arithmetic(po)
    return po


def _confirm_by_arithmetic(po: ParsedPO) -> None:
    """Un-flag OCR numbers that the document's own arithmetic confirms.

    A misread that still satisfies qty × price = amount (and lines sum to the
    total) is vanishingly unlikely, so equations are stronger evidence than
    Tesseract's per-word confidence. Text fields (SKU, description, vendor)
    have no checksum and stay flagged for a human.
    """
    tol = Decimal("1")
    all_ok = bool(po.line_items)
    for n, li in enumerate(po.line_items):
        ok = None not in (li.quantity, li.unit_price, li.line_total) and \
            abs(li.quantity * li.unit_price - li.line_total) <= tol
        all_ok = all_ok and ok
        if ok:
            for f in ("quantity", "unit_price", "line_total"):
                li.low_confidence.discard(f)
                po.low_confidence.discard(f"line_items.{n}.{f}")
    if all_ok and po.document_total is not None:
        if abs(sum(li.line_total for li in po.line_items) - po.document_total) <= tol:
            po.low_confidence.discard("document_total")
            po.notes.append("All amounts confirmed by the document's own arithmetic.")
    if po.document_total is not None and po.amount_in_words_value is not None \
            and abs(po.amount_in_words_value - po.document_total) <= tol:
        po.low_confidence.discard("document_total")
