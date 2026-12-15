"""Build the PDFs the tests need with ReportLab (BSD), never with a PDF reader library.

The tests used to write their PDFs with the PDF library the app read them with. This
module makes the files through one permissive generator so the reading backend can change
without touching the tests' fixtures.

Coordinates follow the convention the old fixtures used: ``x`` from the left
edge and ``y`` the text *baseline* measured down from the top of the page, in
PDF points; sizes in points; fonts are the standard Helvetica and
Helvetica-Bold (the old ``helv`` / ``hebo`` fixtures). The default page is 595 x 842.

Typical use::

    write_pdf(path, [["first line", "second line"]], metadata={"title": "T"})
    write_pdf(path, [[TextRun("Big title", 50, 80, size=18, bold=True)]])
    write_pdf(path, [PageSpec()], password="secret")      # blank, protected
    write_png_pdf(path, png_bytes, 595, 842)               # image only, no text
"""

from __future__ import annotations

import struct
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

try:
    from reportlab.lib.pdfencrypt import StandardEncryption
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfbase.pdfmetrics import stringWidth
    from reportlab.pdfgen.canvas import Canvas
except ImportError as exc:  # loud on purpose: a silent skip would hide failures
    raise ImportError(
        "reportlab is required for the tests: pip install -r requirements.txt"
    ) from exc

PAGE_SIZE: tuple[float, float] = (595, 842)
FONT = "Helvetica"
BOLD_FONT = "Helvetica-Bold"
# The line spacing the one-text-block fixtures use (10 pt text, one line every 14 pt).
LINE_STEP = 14.0
FIRST_BASELINE = 72.0

_METADATA_SETTERS = {
    "title": "setTitle",
    "author": "setAuthor",
    "subject": "setSubject",
    "keywords": "setKeywords",
}


@dataclass(frozen=True)
class TextRun:
    """One string drawn at (``x``, ``y``): ``y`` is the baseline, measured from the page top."""

    text: str
    x: float
    y: float
    size: float = 10.0
    bold: bool = False


@dataclass(frozen=True)
class PageSpec:
    """One page: text runs, grey filled rectangles ``(x0, y0, x1, y1, grey)``, optional size.

    ``y`` values are measured from the top of the page, like ``TextRun.y``.
    """

    runs: Sequence[TextRun] = ()
    rects: Sequence[tuple[float, float, float, float, float]] = ()
    size: tuple[float, float] | None = None


def lines_page(lines: Sequence[str], x: float = 50.0, top: float = FIRST_BASELINE) -> PageSpec:
    """A page with one 10 pt line per string, ``LINE_STEP`` apart, first baseline at ``top``."""
    return PageSpec(
        runs=[TextRun(line, x, top + LINE_STEP * n) for n, line in enumerate(lines)]
    )


def text_width(text: str, size: float, bold: bool = False) -> float:
    """Width of ``text`` in points set in Helvetica (-Bold) at ``size``."""
    return float(stringWidth(text, BOLD_FONT if bold else FONT, size))


def png_size(source: str | Path | bytes) -> tuple[int, int]:
    """(width, height) in pixels from a PNG's header (a file path or the bytes); ValueError if not a PNG."""
    header = (source if isinstance(source, bytes) else Path(source).read_bytes())[:24]
    if header[:8] != b"\x89PNG\r\n\x1a\n" or header[12:16] != b"IHDR":
        raise ValueError("not a PNG file")
    width, height = struct.unpack(">II", header[16:24])
    return int(width), int(height)


def write_pdf(
    path: str | Path,
    pages: Sequence[PageSpec | Sequence[str] | Sequence[TextRun]],
    metadata: Mapping[str, str] | None = None,
    *,
    page_size: tuple[float, float] = PAGE_SIZE,
    password: str | None = None,
) -> Path:
    """Write a PDF and return ``path`` (parent folders are created).

    Each entry of ``pages`` is a ``PageSpec``, a list of ``TextRun`` or a list of plain
    strings (one 10 pt line each, see ``lines_page``). ``metadata`` accepts the keys
    ``title``, ``author``, ``subject`` and ``keywords``; anything not given is written
    empty, so a file made without metadata reads back as having none. ``password``
    makes the file need it to be opened (user and owner password).
    """
    unknown = set(metadata or {}) - set(_METADATA_SETTERS)
    if unknown:
        raise ValueError(f"unsupported metadata keys: {sorted(unknown)}")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    encrypt = StandardEncryption(password, password, strength=128) if password else None
    canvas = Canvas(
        str(path), pagesize=page_size, pageCompression=0, invariant=True, encrypt=encrypt
    )
    canvas.setCreator("")
    for key, setter in _METADATA_SETTERS.items():
        getattr(canvas, setter)((metadata or {}).get(key, ""))
    for entry in pages:
        spec = _as_spec(entry)
        width, height = spec.size or page_size
        canvas.setPageSize((width, height))
        for x0, y0, x1, y1, grey in spec.rects:
            canvas.setFillGray(grey)
            canvas.rect(x0, height - y1, x1 - x0, y1 - y0, stroke=0, fill=1)
        canvas.setFillGray(0)
        for run in spec.runs:
            canvas.setFont(BOLD_FONT if run.bold else FONT, run.size)
            canvas.drawString(run.x, height - run.y, run.text)
        canvas.showPage()
    canvas.save()
    return path


def write_png_pdf(path: str | Path, png: bytes, width: float, height: float) -> Path:
    """Write a one-page PDF whose only content is ``png`` stretched over the page (a "scan")."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    canvas = Canvas(str(path), pagesize=(width, height), pageCompression=0, invariant=True)
    canvas.setCreator("")
    for setter in _METADATA_SETTERS.values():
        getattr(canvas, setter)("")
    canvas.drawImage(ImageReader(BytesIO(png)), 0, 0, width=width, height=height)
    canvas.showPage()
    canvas.save()
    return path


def _as_spec(entry: PageSpec | Sequence[str] | Sequence[TextRun]) -> PageSpec:
    if isinstance(entry, PageSpec):
        return entry
    items = list(entry)
    if all(isinstance(item, str) for item in items):
        return lines_page(items)  # type: ignore[arg-type]
    if all(isinstance(item, TextRun) for item in items):
        return PageSpec(runs=items)  # type: ignore[arg-type]
    raise TypeError("a page must be a PageSpec, a list of strings or a list of TextRun")
