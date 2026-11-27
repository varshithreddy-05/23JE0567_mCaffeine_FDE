"""PO checks. Pure functions: no database, no HTTP - easy to test, impossible to bypass.

The same `run_checks` runs (1) right after extraction, (2) live while the
creator edits, via POST /api/validate, and (3) again inside the submit
transaction on whatever the database holds - "whatever the browser sent".

Severity:
  error   - blocks submit (the five checks the brief requires)
  warning - shown to creator AND approver, does not block (extra safety nets)
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from .money import format_inr, q_money

TOLERANCE = Decimal("1.00")          # brief: within ₹1
MAX_AMOUNT = Decimal("1e13")         # beyond any real PO; protects NUMERIC(18,2)


@dataclass
class LineDraft:
    sku: str | None = None
    description: str | None = None
    quantity: Decimal | None = None
    unit_price: Decimal | None = None
    line_total: Decimal | None = None

    def is_blank(self) -> bool:
        return not any([self.sku, self.description, self.quantity, self.unit_price, self.line_total])


@dataclass
class PODraft:
    po_number: str | None = None
    po_date: date | None = None
    vendor_name: str | None = None
    document_total: Decimal | None = None
    line_items: list[LineDraft] = field(default_factory=list)


@dataclass
class Issue:
    field: str      # path the UI highlights: "po_number", "line_items.2.line_total"
    code: str
    severity: str   # error | warning
    message: str


@dataclass
class CheckReport:
    issues: list[Issue]
    calculated_total: Decimal | None
    totals_match: bool | None        # None = not checked (no line items)
    line_items_checked: bool

    @property
    def blocking(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == "error"]

    @property
    def ok_to_submit(self) -> bool:
        return not self.blocking

    def as_dict(self) -> dict:
        return {
            "issues": [asdict(i) for i in self.issues],
            "calculated_total": None if self.calculated_total is None else format(self.calculated_total, "f"),
            "totals_match": self.totals_match,
            "line_items_checked": self.line_items_checked,
            "ok_to_submit": self.ok_to_submit,
        }


def _blank(s: str | None) -> bool:
    return s is None or not str(s).strip()


def run_checks(
    d: PODraft,
    *,
    duplicate_number: bool = False,
    amount_in_words: Decimal | None = None,
    similar_po_exists: bool = False,
    today: date | None = None,
) -> CheckReport:
    issues: list[Issue] = []
    err = lambda f, c, m: issues.append(Issue(f, c, "error", m))  # noqa: E731
    warn = lambda f, c, m: issues.append(Issue(f, c, "warning", m))  # noqa: E731

    # 1. Required fields ---------------------------------------------------
    for f, label in (("po_number", "PO number"), ("po_date", "PO date"),
                     ("vendor_name", "Vendor name"), ("document_total", "PO total")):
        v = getattr(d, f)
        if v is None or (isinstance(v, str) and _blank(v)):
            err(f, "required", f"{label} is required.")

    # 2. Valid numbers -----------------------------------------------------
    if d.document_total is not None:
        if d.document_total <= 0:
            err("document_total", "not_positive", "PO total must be more than zero.")
        elif d.document_total > MAX_AMOUNT:
            err("document_total", "too_large", "PO total is unrealistically large - please check it.")

    # Keep the caller's row numbers in issue paths (so the UI highlights the right row),
    # but ignore rows the user left completely empty.
    numbered = [(n, li) for n, li in enumerate(d.line_items) if not li.is_blank()]
    lines = [li for _, li in numbered]
    for n, li in numbered:
        p = f"line_items.{n}"
        if _blank(li.description) and _blank(li.sku):
            err(f"{p}.description", "required", f"Line {n + 1}: add an SKU or a description.")
        for f, label in (("quantity", "Quantity"), ("unit_price", "Unit price")):
            v = getattr(li, f)
            if v is None:
                err(f"{p}.{f}", "required", f"Line {n + 1}: {label.lower()} is required.")
            elif v <= 0:
                err(f"{p}.{f}", "not_positive", f"Line {n + 1}: {label.lower()} must be more than zero.")
            elif v > MAX_AMOUNT:
                err(f"{p}.{f}", "too_large", f"Line {n + 1}: {label.lower()} is unrealistically large.")
        if li.line_total is None:
            err(f"{p}.line_total", "required", f"Line {n + 1}: line total is required.")
        elif li.line_total < 0:
            err(f"{p}.line_total", "not_positive", f"Line {n + 1}: line total can't be negative.")

        # 3. Line maths: quantity × unit price = line total (within ₹1) ------
        if li.quantity and li.unit_price and li.line_total is not None and li.quantity > 0 and li.unit_price > 0:
            expected = q_money(li.quantity * li.unit_price)
            if abs(expected - li.line_total) > TOLERANCE:
                err(f"{p}.line_total", "line_math",
                    f"Line {n + 1}: {li.quantity} × {format_inr(li.unit_price)} = {format_inr(expected)}, "
                    f"but the line total says {format_inr(li.line_total)}.")

    # 4. PO maths: sum of line totals = PO total (within ₹1) -----------------
    calculated = None
    totals_match = None
    if lines:
        if all(li.line_total is not None for li in lines):
            calculated = q_money(sum((li.line_total for li in lines), Decimal(0)))
            if d.document_total is not None:
                totals_match = abs(calculated - d.document_total) <= TOLERANCE
                if not totals_match:
                    diff = d.document_total - calculated
                    err("document_total", "po_math",
                        f"Line items add up to {format_inr(calculated)}, but the PO total says "
                        f"{format_inr(d.document_total)} (off by {format_inr(abs(diff))}).")
    else:
        warn("line_items", "line_items_not_checked",
             "Line items not checked - this PO has no line items, so the total could not be verified.")

    # 5. Duplicates (the database unique constraint is the real guard) -----
    if duplicate_number:
        err("po_number", "duplicate",
            f"PO number {d.po_number} already exists, so it can't be added again.")

    # Extra safety nets (warnings) --------------------------------------
    if amount_in_words is not None and d.document_total is not None \
            and abs(amount_in_words - d.document_total) > TOLERANCE:
        warn("document_total", "amount_in_words_mismatch",
             f"The amount in words on the PDF reads {format_inr(amount_in_words)}, "
             f"but the PO total is {format_inr(d.document_total)}. One of them is wrong.")
    if similar_po_exists:
        warn("po_number", "possible_duplicate",
             "Another PO has the same vendor, date and total under a different number. "
             "Check this is not the same order sent twice.")
    today = today or date.today()
    if d.po_date is not None:
        if d.po_date > today + timedelta(days=60):
            warn("po_date", "date_far_future", "PO date is more than two months in the future - check day and month.")
        elif d.po_date < today - timedelta(days=730):
            warn("po_date", "date_old", "PO date is more than two years old.")

    return CheckReport(issues, calculated, totals_match, bool(lines))
