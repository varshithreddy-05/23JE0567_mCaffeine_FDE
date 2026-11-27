"""Positioned words, and the geometry helpers the parser is built on.

Both word sources (the PDF text layer and OCR) produce `Word`s in PDF points
(1/72 inch, origin top-left), so everything downstream is source-agnostic.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from statistics import median


@dataclass(frozen=True)
class Word:
    text: str
    x0: float
    x1: float
    top: float
    bottom: float
    page: int = 0
    conf: float | None = None  # OCR confidence 0-100; None for text-layer words

    @property
    def height(self) -> float:
        return max(self.bottom - self.top, 1.0)

    @property
    def cy(self) -> float:
        return (self.top + self.bottom) / 2

    @property
    def cx(self) -> float:
        return (self.x0 + self.x1) / 2


@dataclass
class Segment:
    """Words on one line that sit close together - roughly one table cell or one label/value."""
    words: list[Word]

    @property
    def text(self) -> str:
        return " ".join(w.text for w in self.words)

    @property
    def x0(self) -> float:
        return self.words[0].x0

    @property
    def x1(self) -> float:
        return self.words[-1].x1

    @property
    def top(self) -> float:
        return min(w.top for w in self.words)

    @property
    def bottom(self) -> float:
        return max(w.bottom for w in self.words)

    @property
    def min_conf(self) -> float | None:
        confs = [w.conf for w in self.words if w.conf is not None]
        return min(confs) if confs else None


@dataclass
class Line:
    words: list[Word]
    page: int
    segments: list[Segment] = field(default_factory=list)

    @property
    def text(self) -> str:
        return " ".join(w.text for w in self.words)

    @property
    def top(self) -> float:
        return min(w.top for w in self.words)

    @property
    def bottom(self) -> float:
        return max(w.bottom for w in self.words)

    @property
    def cy(self) -> float:
        return (self.top + self.bottom) / 2

    @property
    def height(self) -> float:
        return median(w.height for w in self.words)


def group_lines(words: list[Word]) -> list[Line]:
    """Cluster words into visual lines by vertical centre, page by page.

    A word joins the current line when its centre is within ~half a word
    height of the line's running centre. This tolerates the 1-2pt baseline
    jitter between columns (e.g. 'Payment' at 161.9 vs 'Plot' at 163.9).
    """
    lines: list[Line] = []
    for page in sorted({w.page for w in words}):
        page_words = sorted((w for w in words if w.page == page), key=lambda w: (w.cy, w.x0))
        current: list[Word] = []
        centre = 0.0
        for w in page_words:
            if current and abs(w.cy - centre) <= 0.55 * min(w.height, median(x.height for x in current)):
                current.append(w)
                centre = sum(x.cy for x in current) / len(current)
            else:
                if current:
                    lines.append(Line(sorted(current, key=lambda x: x.x0), page))
                current, centre = [w], w.cy
        if current:
            lines.append(Line(sorted(current, key=lambda x: x.x0), page))
    for line in lines:
        line.segments = split_segments(line.words)
    return lines


def split_segments(words: list[Word]) -> list[Segment]:
    """Split a line wherever the horizontal gap is much wider than a word space."""
    if not words:
        return []
    h = median(w.height for w in words)
    gap_limit = max(12.0, 1.6 * h)
    segs: list[list[Word]] = [[words[0]]]
    for prev, w in zip(words, words[1:], strict=False):  # pairs of neighbours
        if w.x0 - prev.x1 > gap_limit:
            segs.append([w])
        else:
            segs[-1].append(w)
    return [Segment(s) for s in segs]


def x_overlap(a0: float, a1: float, b0: float, b1: float) -> float:
    return max(0.0, min(a1, b1) - max(a0, b0))
