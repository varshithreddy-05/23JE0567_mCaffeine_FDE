"""Word sources: the PDF text layer, and OCR of the rendered page.

Both return `Word`s in PDF points so the parser never knows which one ran.
"""
from __future__ import annotations

import logging
import math
import shutil
import threading
from functools import lru_cache

from .words import Word

log = logging.getLogger(__name__)

# One OCR at a time: Tesseract on a 300-DPI A4 page peaks around 150 MB, and the
# free host has 512 MB. A queue of one is the honest capacity of this box.
_OCR_SLOT = threading.BoundedSemaphore(1)


def text_layer_words(page, page_no: int) -> list[Word]:
    words = page.extract_words(keep_blank_chars=False, use_text_flow=False, x_tolerance=2, y_tolerance=2)
    return [Word(w["text"], float(w["x0"]), float(w["x1"]), float(w["top"]), float(w["bottom"]), page_no)
            for w in words if w["text"].strip()]


@lru_cache(maxsize=1)
def ocr_available() -> bool:
    if shutil.which("tesseract") is None:
        return False
    try:
        import pytesseract  # noqa: F401
        return True
    except ImportError:
        return False


class OcrBusy(Exception):
    pass


def _preprocess(img):
    """Greyscale + contrast stretch. Faint scans gain the most; clean renders are unaffected."""
    from PIL import ImageOps
    g = ImageOps.grayscale(img)
    return ImageOps.autocontrast(g, cutoff=1)


def ocr_words(page, page_no: int, dpi: int, timeout: int) -> tuple[list[Word], float]:
    """Render one page and OCR it. Returns (de-skewed words with confidence, skew in degrees)."""
    import pytesseract
    from pytesseract import Output

    if not _OCR_SLOT.acquire(timeout=timeout):
        raise OcrBusy("Another document is being read right now. Please try again in a moment.")
    try:
        img = _preprocess(page.to_image(resolution=dpi).original)
        # psm 3 = automatic page segmentation. We tried psm 11 (sparse text) first on the
        # theory that it suits boxed forms - measured on sample_4 it silently dropped the
        # whole "Grand Total" box and the single-digit Sr. numbers; psm 3/4 kept both.
        # We do our own layout analysis on the word boxes, so reading order is irrelevant.
        data = pytesseract.image_to_data(img, lang="eng", config="--oem 1 --psm 3",
                                         output_type=Output.DICT, timeout=timeout)
    finally:
        _OCR_SLOT.release()

    scale = 72.0 / dpi
    raw = []
    for i, text in enumerate(data["text"]):
        text = (text or "").strip()
        conf = float(data["conf"][i])
        if not text or conf < 0:
            continue
        x, y, w, h = data["left"][i], data["top"][i], data["width"][i], data["height"][i]
        line_id = (data["block_num"][i], data["par_num"][i], data["line_num"][i])
        raw.append((text, x, y, w, h, conf, line_id))

    angle = estimate_skew(raw)
    cx, cy = img.width / 2, img.height / 2
    cos_a, sin_a = math.cos(angle), math.sin(angle)
    out = []
    for text, x, y, w, h, conf, _ in raw:
        if abs(angle) >= SKEW_MIN_RAD:
            # rotate the word's centre back by -angle around the page centre
            mx, my = x + w / 2 - cx, y + h / 2 - cy
            nx, ny = cx + mx * cos_a + my * sin_a, cy - mx * sin_a + my * cos_a
            x, y = nx - w / 2, ny - h / 2
        out.append(Word(text, x * scale, (x + w) * scale, y * scale, (y + h) * scale, page_no, conf))
    return out, math.degrees(angle)


SKEW_MIN_RAD = math.radians(0.25)
SKEW_MAX_RAD = math.radians(10)


def estimate_skew(raw: list) -> float:
    """Page tilt in radians, from the slope of the text lines Tesseract found.

    A 1.5 degree tilt moves the right end of a 500pt table row ~13pt down - more
    than a line height - so rows would split apart in our line grouping.
    Tesseract recognises tilted words fine and already knows which words share
    a line; we fit a slope through each of its lines and take the
    length-weighted median. Rotating the word *boxes* back is exact and costs
    nothing - no second OCR pass.
    """
    lines: dict = {}
    for _text, x, y, w, h, conf, line_id in raw:
        if conf >= 50:
            lines.setdefault(line_id, []).append((x + w / 2, y + h / 2))
    samples = []
    for pts in lines.values():
        if len(pts) < 3:
            continue
        xs = [p[0] for p in pts]
        span = max(xs) - min(xs)
        if span < 200:  # pixels at 300 DPI: too short to measure a slope reliably
            continue
        mx = sum(xs) / len(xs)
        my = sum(p[1] for p in pts) / len(pts)
        den = sum((px - mx) ** 2 for px, _ in pts)
        if den:
            slope = sum((px - mx) * (py - my) for px, py in pts) / den
            samples.append((math.atan(slope), span))
    if not samples:
        return 0.0
    samples.sort()
    half, acc = sum(s for _, s in samples) / 2, 0.0
    for a, s in samples:
        acc += s
        if acc >= half:
            return a if abs(a) <= SKEW_MAX_RAD else 0.0
    return 0.0
