"""Is this text layer worth trusting?

The brief: "Check whether the text makes sense, not only how much there is."
sample_4 has 374 characters of text - plenty by volume - but every one is
noise (`×¸÷ ¿«°×¦¶`), because the PDF embeds a font without a usable
character map. A length check would happily parse that garbage.

We score each page on three independent signals and require all of them:

1. Character plausibility - share of characters that a PO could contain
   (letters, digits, common punctuation, ₹). Garbled fonts map glyphs to
   Latin-1 symbols or `(cid:NN)` placeholders, which tank this ratio.
2. Word plausibility - share of alphabetic tokens that look like real
   words: contain a vowel, no long consonant runs, or are known domain words.
3. Domain anchors - does the page mention at least two PO concepts
   (order, total, qty, vendor, date, amount ...)? A clean but unrelated PDF
   (a CV, a menu) passes 1 and 2 but fails here.

Verdicts: ok | no_text (a scan: picture of text) | garbled (text exists but is nonsense).
"""
from __future__ import annotations

import re
import string
from dataclasses import dataclass, field

_PLAUSIBLE_CHARS = set(string.ascii_letters + string.digits + " .,:;-/()#&%'\"₹@+*_[]|!?$=<>\n\t–—’‘“”•")
_CID = re.compile(r"\(cid:\d+\)")
_ANCHORS = {
    "purchase", "order", "po", "p.o.", "total", "qty", "quantity", "vendor", "supplier", "date",
    "amount", "rate", "price", "description", "sku", "item", "gst", "gstin", "invoice", "delivery",
    "payment", "terms", "unit", "rs", "rs.", "inr", "grand", "subtotal", "hsn", "code",
}
_VOWELS = set("aeiouyAEIOUY")
_LONG_CONSONANT_RUN = re.compile(r"[bcdfghjklmnpqrstvwxz]{5,}", re.IGNORECASE)

MIN_CHARS_FOR_TEXT = 25
MIN_CHAR_RATIO = 0.90
MIN_WORD_RATIO = 0.60
MIN_ANCHORS = 2


@dataclass
class PageQuality:
    page: int
    verdict: str  # ok | no_text | garbled
    chars: int
    char_ratio: float
    word_ratio: float
    anchors: list[str]
    has_images: bool
    reasons: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "page": self.page + 1, "verdict": self.verdict, "chars": self.chars,
            "char_ratio": round(self.char_ratio, 3), "word_ratio": round(self.word_ratio, 3),
            "anchors": self.anchors, "has_images": self.has_images, "reasons": self.reasons,
        }


def _wordlike(tok: str) -> bool:
    core = tok.strip(".,:;()[]#\"'!?-")
    if any(c not in _PLAUSIBLE_CHARS for c in core):
        return False  # 'U«¿¦®' is not a word, even though it contains a letter
    letters = "".join(c for c in core if c.isalpha())
    if len(letters) < 2:
        return True  # single letters / codes are neutral
    if letters.lower() in _ANCHORS:
        return True
    if not all(c in string.ascii_letters for c in letters):
        return False
    if not any(c in _VOWELS for c in letters):
        return letters.isupper() and len(letters) <= 5  # acronyms: GST, LLP, MIDC
    return not _LONG_CONSONANT_RUN.search(letters)


def assess_page(text: str, page: int, has_images: bool) -> PageQuality:
    chars = [c for c in text if not c.isspace()]
    n = len(chars)
    cid_hits = len(_CID.findall(text))
    if n < MIN_CHARS_FOR_TEXT:
        reason = "The page is an image with no text inside (a scan or photo)." if has_images \
            else "The page has almost no text."
        return PageQuality(page, "no_text", n, 0.0, 0.0, [], has_images, [reason])

    char_ratio = sum(c in _PLAUSIBLE_CHARS for c in chars) / n
    if cid_hits:
        char_ratio = min(char_ratio, 1 - min(1.0, cid_hits * 6 / n))
    tokens = [t for t in re.split(r"\s+", text) if t and not t.replace(",", "").replace(".", "").isdigit()]
    word_ratio = sum(_wordlike(t) for t in tokens) / len(tokens) if tokens else 0.0
    lowered = {t.lower().strip(":.,#") for t in re.split(r"\s+", text)}
    anchors = sorted(a for a in _ANCHORS if a.strip(".") in lowered or a in lowered)

    reasons = []
    if char_ratio < MIN_CHAR_RATIO:
        reasons.append(f"{(1 - char_ratio):.0%} of characters are symbols a PO would not contain")
    if word_ratio < MIN_WORD_RATIO:
        reasons.append(f"only {word_ratio:.0%} of words look like real words")
    verdict = "ok" if not reasons else "garbled"
    return PageQuality(page, verdict, n, char_ratio, word_ratio, anchors, has_images, reasons)


def looks_like_po(pages: list[PageQuality]) -> bool:
    """Document-level signal 3: the readable pages, together, talk about a PO.
    Checked across pages because page 2 of a long PO may only hold table rows."""
    found = set()
    for p in pages:
        if p.verdict == "ok":
            found.update(p.anchors)
    return len(found) >= MIN_ANCHORS
