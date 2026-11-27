"""Extraction orchestrator: decide, per page, where the words come from.

    page text layer ──assess──▶ ok ────────────────▶ use text-layer words
                          │
                          ├──▶ no_text (scan) ──┐
                          └──▶ garbled ─────────┴─▶ OCR enabled? ──▶ OCR words ──assess──▶ ok ▶ use
                                                         │                           └──▶ give up on page
                                                         └──▶ no: manual entry

The decision is per page, so a PO whose page 1 is digital and page 2 is a
scanned annexure still gets read ("hybrid"). Whatever the source, the words
go through the same parser and - later - the same server-side checks.
"""
from __future__ import annotations

import io
import logging
import time
from dataclasses import dataclass, field

import pdfplumber

from ..config import Settings
from .parser import ParsedPO, parse
from .quality import PageQuality, assess_page, looks_like_po
from .sources import OcrBusy, ocr_available, ocr_words, text_layer_words
from .words import Word, group_lines

log = logging.getLogger(__name__)

MESSAGES = {
    "no_text": "This PDF is a scanned picture of a page, so it can't be read automatically. "
               "Please type the details from the PDF shown alongside.",
    "garbled": "This PDF looks normal on screen, but the text stored inside it is scrambled, so it can't be "
               "read automatically. Please type the details from the PDF shown alongside.",
    "not_po": "We could read this PDF, but it doesn't look like a purchase order. "
              "Please check the file, or type the details by hand.",
    "ocr": "This PDF is a scan, so it was read with OCR (text recognition). OCR can misread characters - "
           "please check every field against the PDF, especially the highlighted ones.",
    "text_layer": "Read automatically from the PDF's text. Please review before submitting.",
    "nothing_found": "We could read the text, but couldn't find the PO fields. Please fill them in.",
}


class UnreadablePdf(Exception):
    """The upload is not a PDF we can open at all (corrupt, encrypted, not a PDF)."""


@dataclass
class ExtractionResult:
    method: str                    # text_layer | ocr | hybrid | manual
    readable: bool
    message: str
    po: ParsedPO | None
    pages: int
    quality: list[dict] = field(default_factory=list)
    ocr_pages: list[int] = field(default_factory=list)
    duration_ms: int = 0
    verdict: str = "ok"            # ok | no_text | garbled | not_po | nothing_found


def _page_text(words: list[Word]) -> str:
    return " ".join(w.text for w in words)


def extract(pdf_bytes: bytes, settings: Settings) -> ExtractionResult:
    started = time.perf_counter()
    try:
        pdf = pdfplumber.open(io.BytesIO(pdf_bytes))
    except Exception as exc:  # pdfminer raises a zoo of types for broken/encrypted files
        raise UnreadablePdf("This file can't be opened as a PDF (it may be damaged or password-protected).") from exc

    with pdf:
        try:
            n_pages = len(pdf.pages)
        except Exception as exc:
            raise UnreadablePdf("This file can't be opened as a PDF (it may be damaged).") from exc
        if n_pages == 0:
            raise UnreadablePdf("This PDF has no pages.")
        if n_pages > settings.max_pdf_pages:
            raise UnreadablePdf(f"This PDF has {n_pages} pages; the limit is {settings.max_pdf_pages}.")

        words: list[Word] = []
        qualities: list[PageQuality] = []
        report: list[dict] = []
        sources: set[str] = set()
        ocr_pages: list[int] = []
        can_ocr = settings.ocr_enabled and ocr_available()

        for i, page in enumerate(pdf.pages):
            tl = text_layer_words(page, i)
            q = assess_page(_page_text(tl), i, has_images=bool(page.images))
            entry = q.as_dict()
            if q.verdict == "ok":
                words.extend(tl)
                sources.add("text_layer")
                qualities.append(q)
            elif can_ocr and len(ocr_pages) < settings.ocr_max_pages:
                skew = 0.0
                try:
                    ow, skew = ocr_words(page, i, settings.ocr_dpi, settings.ocr_timeout_seconds)
                except OcrBusy:
                    raise
                except Exception:  # tesseract crash/timeout must not kill the upload
                    log.exception("ocr_failed page=%s", i + 1)
                    ow = []
                oq = assess_page(_page_text(ow), i, has_images=True)
                entry["ocr"] = oq.as_dict() | {"skew_corrected_deg": round(skew, 2)}
                ocr_pages.append(i + 1)
                if oq.verdict == "ok":
                    words.extend(ow)
                    sources.add("ocr")
                    qualities.append(oq)
                else:
                    qualities.append(q)
            else:
                qualities.append(q)
            report.append(entry)

    def done(**kw) -> ExtractionResult:
        return ExtractionResult(pages=n_pages, quality=report, ocr_pages=ocr_pages,
                                duration_ms=int((time.perf_counter() - started) * 1000), **kw)

    if not words:
        verdict = "garbled" if any(q.verdict == "garbled" for q in qualities) else "no_text"
        return done(method="manual", readable=False, message=MESSAGES[verdict], po=None, verdict=verdict)
    if not looks_like_po(qualities):
        return done(method="manual", readable=False, message=MESSAGES["not_po"], po=None, verdict="not_po")

    method = "hybrid" if len(sources) > 1 else next(iter(sources))
    po = parse(group_lines(words), ocr="ocr" in sources)
    found_anything = po.po_number or po.document_total is not None or po.line_items
    if not found_anything:
        return done(method=method, readable=True, message=MESSAGES["nothing_found"], po=po, verdict="nothing_found")
    message = MESSAGES["ocr"] if "ocr" in sources else MESSAGES["text_layer"]
    return done(method=method, readable=True, message=message, po=po)
