"""The only place a PDF library is touched.

``extract``, ``titleguess`` and ``ocr`` read PDFs exclusively through this
module. A *backend* implements the small ``PdfDocument`` interface below; the
rest of the code never sees library objects. The only backend shipped is
``"pdfium"`` (``refdiver.pdfio_pdfium``, on ``pypdfium2``), the default; it is
imported lazily on first use. Other backends (the comparison harness
``scripts/compare_pdf_backends.py`` loads one from outside the repo) are
registered with ``register_backend`` and selected with ``set_backend``.

Interface
---------
``open_pdf(path) -> PdfDocument``
    Opens a PDF with the selected backend. Raises ``ExtractError`` when the
    file cannot be opened ("Cannot open PDF <path>: ...") or needs a password
    ("PDF is password protected: <path>"). A document is never returned in a
    state where its pages cannot be read for lack of a password.

``PdfDocument`` (abstract base class, also a context manager)
    ``metadata: dict[str, str]``
        The document information dictionary under the keys ``title``,
        ``author``, ``subject``, ``keywords``, ``creator``, ``producer``,
        ``creationDate``, ``modDate`` (missing keys may be absent; values are
        never ``None``, an empty string means "not set").
    ``page_count: int``
    ``page_text(i) -> str``
        Plain text of page ``i`` (0-based) in reading order, with newlines
        between lines, as the DOI regex and the cover-page patterns expect.
        Not cleaned in any way.
    ``page_lines(i) -> list[Line]``
        The text lines of page ``i`` in reading order. See ``Line``.
    ``page_height(i)`` / ``page_width(i) -> float``
        Page size in PDF points (1/72 inch), rotation applied.
    ``render_page(i, zoom) -> bytes``
        The page rendered to a PNG (RGB, no alpha, white background).
        ``zoom`` is pixels per PDF point: 1.0 is 72 dpi, 300 / 72 is 300 dpi.
        The image is ``ceil(width * zoom - 0.001)`` by
        ``ceil(height * zoom - 0.001)`` pixels (the pdfium backend's rule, the
        pixel rounding MuPDF used; a backend may round differently).
    ``close()``
        Release the document; also called by leaving the ``with`` block.

    Out-of-range page indexes raise ``IndexError``. Any other backend failure
    while reading a page may raise any exception; callers that need to
    recover (``ocr``) catch ``Exception`` around the call.

``Line`` units and conventions
    ``text``    the line's text, already cleaned with ``clean_line``
                (whitespace collapsed, soft hyphens dropped, ligatures
                expanded by NFKC); never empty.
    ``size``    the dominant font size in PDF points: the size that covers
                the most characters of the line, sizes rounded to the nearest
                half point, ties going to the larger size. A trailing run of
                digits/symbols set much smaller than the rest of the line (a
                footnote marker) is left out of both the text and the size.
    ``bold``    True when more than half of the line's characters are in a
                bold font.
    ``top`` / ``bottom``
                the line's vertical extent in PDF points measured from the
                top of the page (y grows downward), so ``top < bottom``.

Where the line logic lives
    Footnote-marker removal and the dominant-size calculation need font spans
    (text runs with one size and one font), which are a library detail. They
    therefore live in the backend: ``page_lines`` returns finished ``Line``
    objects and ``titleguess`` only applies its layout heuristics to them.
    A new backend must reproduce the rules above (``FOOTNOTE_SIZE_RATIO`` and
    ``clean_line`` are shared helpers for that).

Backend selection
    ``get_backend()`` / ``set_backend(name)`` / ``use_backend(name)`` (a
    context manager that restores the previous choice) / ``register_backend``.
"""

from __future__ import annotations

import importlib
import re
import unicodedata
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

# A trailing span this much smaller than its line is a footnote marker.
FOOTNOTE_SIZE_RATIO = 0.8

DEFAULT_BACKEND = "pdfium"

_WS_RE = re.compile(r"\s+")


class ExtractError(Exception):
    """The PDF could not be opened or read (corrupt, encrypted, not a PDF)."""


@dataclass(frozen=True)
class Line:
    """One line of page text with its layout; units are in the module docstring."""

    text: str
    size: float
    bold: bool
    top: float
    bottom: float


def clean_line(text: str) -> str:
    """Collapse whitespace, drop soft hyphens, expand ligatures (NFKC: "ﬁ" -> "fi")."""
    return _WS_RE.sub(" ", unicodedata.normalize("NFKC", text.replace("\xad", ""))).strip()


class PdfDocument(ABC):
    """An open PDF; the interface every backend implements (see module docstring)."""

    @property
    @abstractmethod
    def metadata(self) -> dict[str, str]:
        """Document information dictionary (keys in the module docstring), no ``None`` values."""

    @property
    @abstractmethod
    def page_count(self) -> int:
        """Number of pages."""

    @abstractmethod
    def page_text(self, index: int) -> str:
        """Plain text of page ``index`` (0-based) in reading order."""

    @abstractmethod
    def page_lines(self, index: int) -> list[Line]:
        """Text lines of page ``index`` in reading order."""

    @abstractmethod
    def page_height(self, index: int) -> float:
        """Height of page ``index`` in PDF points, rotation applied."""

    @abstractmethod
    def page_width(self, index: int) -> float:
        """Width of page ``index`` in PDF points, rotation applied."""

    @abstractmethod
    def render_page(self, index: int, zoom: float) -> bytes:
        """Page ``index`` as PNG bytes at ``zoom`` pixels per PDF point."""

    @abstractmethod
    def close(self) -> None:
        """Release the document."""

    def __enter__(self) -> PdfDocument:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


Opener = Callable[[Path], PdfDocument]

_OPENERS: dict[str, Opener] = {}
# Built-in backends imported on first use: name -> module with ``open_pdf``.
_LAZY_BACKENDS: dict[str, str] = {"pdfium": "refdiver.pdfio_pdfium"}
_backend = DEFAULT_BACKEND


def register_backend(name: str, opener: Opener) -> None:
    """Make ``opener(path) -> PdfDocument`` available as backend ``name``.

    The opener must raise ``ExtractError`` for an unreadable or password
    protected file, like ``open_pdf``. Registering an existing name replaces it.
    """
    _OPENERS[name] = opener


def _resolve(name: str) -> Opener:
    opener = _OPENERS.get(name)
    if opener is None and name in _LAZY_BACKENDS:
        opener = importlib.import_module(_LAZY_BACKENDS[name]).open_pdf
        _OPENERS[name] = opener
    if opener is None:
        known = sorted(set(_OPENERS) | set(_LAZY_BACKENDS))
        raise ValueError(f"Unknown PDF backend {name!r} (known: {', '.join(known)})")
    return opener


def get_backend() -> str:
    """The name of the backend ``open_pdf`` currently uses."""
    return _backend


def set_backend(name: str) -> None:
    """Select the backend ``open_pdf`` uses from now on (ValueError if unknown)."""
    global _backend
    _resolve(name)  # fail here, not at the next open
    _backend = name


@contextmanager
def use_backend(name: str) -> Iterator[None]:
    """Temporarily select backend ``name`` (restores the previous one on exit)."""
    previous = get_backend()
    set_backend(name)
    try:
        yield
    finally:
        set_backend(previous)


def open_pdf(path: str | Path) -> PdfDocument:
    """Open ``path`` with the selected backend; see the module docstring."""
    return _resolve(_backend)(Path(path))


__all__ = [
    "DEFAULT_BACKEND", "ExtractError", "FOOTNOTE_SIZE_RATIO", "Line", "PdfDocument",
    "clean_line", "get_backend", "open_pdf", "register_backend", "set_backend", "use_backend",
]
