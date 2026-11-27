"""Request bodies and payload -> domain conversion.

Numbers and dates arrive as strings ("1,24,500.00", "15-11-2026") because
that's what people type; they are parsed here with the same lenient-but-
strict parsers the PDF reader uses. A value that can't be parsed becomes a
field issue the UI highlights, not a silent null.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .checks import Issue, LineDraft, PODraft
from .dates import parse_date
from .money import parse_money, q_money, q_price, q_qty

Num = Union[str, int, float, None]  # noqa: UP007  - JSON gives us any of these
Text = Annotated[str | None, Field(default=None, max_length=500)]


class LineIn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    sku: Annotated[str | None, Field(max_length=64)] = None
    description: Text = None
    quantity: Num = None
    unit_price: Num = None
    line_total: Num = None


class POIn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    po_number: Annotated[str | None, Field(max_length=64)] = None
    po_date: Annotated[str | None, Field(max_length=40)] = None
    vendor_name: Annotated[str | None, Field(max_length=200)] = None
    document_total: Num = None
    line_items: Annotated[list[LineIn], Field(max_length=300)] = []


class POUpdate(POIn):
    version: int


class VersionIn(BaseModel):
    """`version` = the PO version the user was looking at. Optional for curl users;
    the UI always sends it so nobody approves a PO that changed under them."""
    version: int | None = None


class RejectIn(VersionIn):
    # validate_default: a body of {} must hit the same "reason required" check as {"reason": ""}.
    # (Without it Pydantic skips validators on defaults, and only the DB CHECK constraint caught it.)
    reason: Annotated[str, Field(max_length=1000, validate_default=True)] = ""

    @field_validator("reason")
    @classmethod
    def _non_empty(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("A reason is required to reject a PO.")
        return v


class LoginIn(BaseModel):
    username: Annotated[str, Field(min_length=1, max_length=64)]
    password: Annotated[str, Field(min_length=1, max_length=200)]


def _clean(s: str | None) -> str | None:
    if s is None:
        return None
    s = " ".join(str(s).split())
    return s or None


def _num(value: Num, path: str, label: str, issues: list[Issue], quant) -> Decimal | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, float):
        value = repr(value)  # 245.5 -> "245.5"; never Decimal(float)
    parsed = parse_money(str(value))
    if parsed is None:
        issues.append(Issue(path, "invalid_number", "error", f"{label}: '{value}' is not a valid number."))
        return None
    return quant(parsed)


def to_draft(p: POIn) -> tuple[PODraft, list[Issue]]:
    issues: list[Issue] = []
    d = PODraft(po_number=_clean(p.po_number), vendor_name=_clean(p.vendor_name))
    if p.po_date and p.po_date.strip():
        d.po_date = parse_date(p.po_date)
        if d.po_date is None:
            issues.append(Issue("po_date", "invalid_date", "error",
                                f"PO date '{p.po_date}' isn't a valid date. Use DD-MM-YYYY, e.g. 15-11-2026."))
    d.document_total = _num(p.document_total, "document_total", "PO total", issues, q_money)
    for n, li in enumerate(p.line_items):
        path = f"line_items.{n}"
        line = LineDraft(
            sku=_clean(li.sku), description=_clean(li.description),
            quantity=_num(li.quantity, f"{path}.quantity", f"Line {n + 1} quantity", issues, q_qty),
            unit_price=_num(li.unit_price, f"{path}.unit_price", f"Line {n + 1} unit price", issues, q_price),
            line_total=_num(li.line_total, f"{path}.line_total", f"Line {n + 1} line total", issues, q_money),
        )
        d.line_items.append(line)
    return d, issues
