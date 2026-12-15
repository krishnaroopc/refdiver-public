"""PDF backend on ``pypdfium2`` (Google's PDFium; BSD-3 / Apache-2.0) for ``refdiver.pdfio``.

The default (and only shipped) backend, ``"pdfium"``; ``pdfio`` imports this module
lazily, so ``pypdfium2`` is only needed once a PDF is opened. Everything
the interface promises (see the ``pdfio`` module docstring) is rebuilt here
from PDFium's per-character data, imitating what the MuPDF-based backend that
preceded it reported, because the DOI regex and the title heuristics were tuned
on that output.

How text is rebuilt
-------------------
Characters
    PDFium's text page gives, per character: the Unicode value, the origin,
    the glyph box, a "loose" box (font ascent to descent, and from the origin
    to the larger of the advance and the glyph's right edge), the font size
    (``FPDFText_GetFontSize``, the size set with ``Tf``) and the character's
    matrix (``FPDFText_GetMatrix``, text matrix times CTM). The size used
    everywhere is ``Tf size * sqrt(|det(matrix)|)``, which is how MuPDF
    gets its span sizes (checked: text scaled by ``Tm`` or ``cm``, ``Tz``).
    No ``pdfminer.six`` layer is needed. The advance (where the next
    character would start) is the font's width for the character
    (``FPDFFont_GetGlyphWidth``), because the loose box of an overhanging
    glyph such as "f" is wider than its advance; PDFium's own inserted
    spaces and line breaks (``FPDFText_IsGenerated``) are ignored.

Order
    PDFium sorts text objects that share a baseline left to right; MuPDF keeps
    content-stream order. The characters are therefore put back in content
    order: the page's objects (and those inside form XObjects) are numbered
    in stream order, and each character is sorted by the number of the text
    object it belongs to (``FPDFText_GetTextObject``). MuPDF also reads the
    text of annotation appearances (after the content); PDFium's text page
    does not, so a page with annotations is flattened first (in memory, in a
    second handle of the file, because flattening rewrites the page's boxes:
    the visible box, page sizes and renders come from the untouched handle;
    the file is never written).

Clipping
    Like MuPDF's default ``TEXT_CLIP``, a character whose glyph box lies
    entirely outside its clip path (bounding box of the path, intersected
    through enclosing forms) is dropped; one straddling the edge is kept.
    (Seen in the real library: a whole manuscript page pasted as a figure in a
    form XObject, clipped to the figure.)

Lines and blocks (MuPDF's stext rules, measured on the MuPDF-based backend this one replaced)
    Walking the characters in content order, the step from the end of the
    previous character (its origin plus its advance) to the next origin is
    split into a part along the text direction and a part across it, both in
    units of the NEW character's size:

    * across < ``BASE_MAX_DIST``: same baseline. Along in
      [-``SPACE_MAX_DIST``, ``SPACE_DIST``): appended; along in
      [``SPACE_DIST``, ``SPACE_MAX_DIST``): appended after a space (unless the
      previous character is one); otherwise a new line in the same block (a
      column gap, or a jump back). A space inserted for a gap of more than
      ``SYNTHETIC_SPACE_DIST`` is MuPDF's "synthetic" space, a span of its
      own: ``page_text`` keeps it, ``page_lines`` drops it with the other
      whitespace-only spans, so such words run together there, as they did
      in the MuPDF-based backend (titleguess copes with titles that lost their spaces).
    * across > ``PARAGRAPH_DIST``: a new block.
    * otherwise a new line; it also starts a new block when the character
      starts a new text object (one text-showing operator) and sits more than
      ``INDENT_NEW_BLOCK`` points right of the current line's start (an
      indented or centred line).
    * a change of writing direction starts a new block.

    ``page_text`` is every line's characters plus ``"\\n"`` in content order
    (MuPDF's plain-text output); ``page_lines`` sorts the blocks by
    (bottom, left) first, as MuPDF's sorted extraction does. Two columns written
    one after the other therefore stay separate; a gap wider than
    ``SPACE_MAX_DIST`` never joins two columns into one line.

Spans, size, bold, footnote markers
    A span is a run of characters with the same font, size and bold flag. The
    footnote-marker rule, the half-point dominant size (weighted by the
    stripped length of each span) and the bold majority are applied exactly
    as in the MuPDF-based backend. Bold means the font's base name contains
    "bold" (any case; so "Semibold" is bold and "Arial-Black" is not, as in
    MuPDF), the descriptor's ForceBold flag, or the bold style bit of the
    embedded font program (so a Type 1 ``CMBX`` with ``/Weight (Bold)`` is
    bold, a CFF or non-embedded one without it is not, as in MuPDF), read from
    ``FPDFFont_GetFontData`` the way FreeType gives it to MuPDF
    (``font_program_bold``: OS/2 fsSelection / head macStyle, CFF or Type 1
    Weight "Bold"/"Black"), so "TimesNewRomanBdMS" or a subset "F12" with a
    bold program is bold. ``FPDFFont_GetWeight`` is NOT used: PDFium derives
    it from the descriptor's StemV (regular fonts report 704 or 744 in the
    real library), which made whole papers bold.

ActualText
    Under an ``/ActualText`` marked-content span PDFium reports every
    replacement character at the span's first origin with an ink-only box.
    Such characters take their advance from the font, and one that repeats
    the previous character's origin with a glyph box of its own is moved to
    where the previous advance ends (MuPDF ignores ActualText and reads the
    glyphs), so "(NM) Tj" under ActualText "NM" stays "NM" next to "R".

Unmapped glyphs
    A glyph whose ToUnicode entry is ``<FFFF>`` (CID 0 on HAL cover pages)
    comes out of PDFium as the font's first multi-letter entry ("ff"), as
    letters sharing one origin and an outline-less box. MuPDF reports U+FFFF;
    such a group becomes one U+FFFF here.

Coordinates
    Like MuPDF: points from the top-left corner of the page's visible box
    (crop box within media box), y growing downward, NOT rotated by the
    page's ``/Rotate`` (MuPDF reports text of a rotated page in the
    unrotated frame too), while ``page_width``/``page_height`` are rotated.
    A character whose glyph box lies entirely outside that box (a space: its
    origin) is dropped, as MuPDF's mediabox clip does. ``top``/``bottom`` come
    from PDFium's loose boxes (the font's ascent/descent); MuPDF uses its
    own font metrics, so they differ by up to about 0.2 em (titleguess
    compares them only with the footer line and with a 1.5-em gap).

Hyphens and ligatures
    PDFium turns a hyphen (U+002D or U+00AD) that ends a line into U+0002 and
    the original is lost; it is written back as ``"-"``, but only where
    ``FPDFText_IsHyphen`` says the U+0002 is that mark: a real glyph that
    maps to U+0002 (seen after a DOI in a real paper, from a symbol font
    without a ToUnicode map) stays U+0002, as with MuPDF. A DOI split after a
    hyphen therefore reads ``.../abc-\\ndef`` as with MuPDF and the DOI regex
    joins it the same way. Only a line-final SOFT hyphen differs: MuPDF
    keeps ``"\\xad"`` (dropped when the DOI is normalised, so ``abcdef``), this
    backend gives ``abc-def``. PDFium splits ligature glyphs into their
    letters ("ﬁ" -> "f", "i", both with the glyph's box); MuPDF keeps
    U+FB01. ``clean_line`` (NFKC) makes the lines equal; ``page_text`` differs
    by exactly that expansion. PDFium also drops repeated spaces inside a text
    run ("a   b" -> "a b"); whitespace is collapsed by every consumer.

Metadata
    ``FPDF_GetMetaText`` decodes a string without a UTF-16 BOM as
    PDFDocEncoding; MuPDF decodes such a string as UTF-8 when it is valid
    UTF-8 (producers write UTF-8 bytes into ``/Author``). The PDFDocEncoding
    decode is undone and valid UTF-8 is read as UTF-8 (``_utf8_like_mupdf``).

Rendering
    ``render_page`` makes an RGB image of ``ceil(width * zoom - 0.001)`` by
    ``ceil(height * zoom - 0.001)`` pixels, which is MuPDF's pixmap rounding
    (``fz_round_rect``), so the OCR image has the pixel size MuPDF gave it; the page
    is drawn with annotations on white and written as a PNG with ``zlib``.

Threads
    PDFium is not thread-safe; every call into it holds ``_LOCK``.
"""

from __future__ import annotations

import ctypes
import math
import re
import struct
import threading
import zlib
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import pypdfium2  # noqa: F401  (importing the package initialises the PDFium library)
import pypdfium2.raw as pdfium_c

from refdiver.pdfio import FOOTNOTE_SIZE_RATIO, ExtractError, Line, PdfDocument, clean_line

# MuPDF stext thresholds, in units of the next character's font size.
SPACE_DIST = 0.15
SPACE_MAX_DIST = 0.8
SYNTHETIC_SPACE_DIST = 0.3
BASE_MAX_DIST = 0.8
PARAGRAPH_DIST = 1.5
# A new line starting this many points right of the current line's start (and
# in a new text object) starts a new block.
INDENT_NEW_BLOCK = 0.5
# MuPDF's fz_round_rect tolerance (pixels) when sizing a rendered page.
RENDER_EPSILON = 0.001
# Sizes below this are treated as this (avoids dividing by a zero font size).
MIN_SIZE = 0.01
# A glyph box thinner than this many ems has no real outline (".notdef").
NO_OUTLINE = 0.01
# Descriptor flag "ForceBold" (PDF 32000, table 123, bit 19).
FORCE_BOLD_FLAG = 1 << 18

# No "CMBX" rule: MuPDF calls a TeX bold font bold only when its program says so
# (a Type 1 CMBX has /Weight (Bold); a CFF CMBX12 in the real library has none,
# and a non-embedded CMBX12 is not bold either).
_BOLD_NAME_RE = re.compile(r"bold", re.IGNORECASE)
_HYPHEN_MARK = "\x02"  # PDFium's replacement for a line-ending hyphen
_NO_UNICODE = "￿"  # what MuPDF reports for a glyph whose ToUnicode is <FFFF>
_OWN_SPAN = ("", -1.0, False)  # style of an inserted space that forms its own span
_META_KEYS = (
    ("title", b"Title"), ("author", b"Author"), ("subject", b"Subject"),
    ("keywords", b"Keywords"), ("creator", b"Creator"), ("producer", b"Producer"),
    ("creationDate", b"CreationDate"), ("modDate", b"ModDate"), ("trapped", b"Trapped"),
)
_LOAD_ERRORS = {
    pdfium_c.FPDF_ERR_FILE: "file not found or could not be opened",
    pdfium_c.FPDF_ERR_FORMAT: "not a PDF or corrupted",
    pdfium_c.FPDF_ERR_SECURITY: "unsupported security scheme",
    pdfium_c.FPDF_ERR_PAGE: "page not found or content error",
}

_LOCK = threading.RLock()


def _address(pointer: object) -> int:
    """The address of a PDFium handle (0 for NULL), usable as a dict key."""
    return ctypes.cast(pointer, ctypes.c_void_p).value or 0


# --------------------------------------------------------------------------
# Clip rectangles (MuPDF drops characters entirely outside the clip)
# --------------------------------------------------------------------------

_Rect = tuple[float, float, float, float]  # left, bottom, right, top (PDF space, y up)
_Affine = tuple[float, float, float, float, float, float]  # a b c d e f


def _compose(outer: _Affine, inner: _Affine) -> _Affine:
    """The matrix applying ``inner`` first, then ``outer``."""
    a1, b1, c1, d1, e1, f1 = inner
    a2, b2, c2, d2, e2, f2 = outer
    return (a1 * a2 + b1 * c2, a1 * b2 + b1 * d2, c1 * a2 + d1 * c2, c1 * b2 + d1 * d2,
            e1 * a2 + f1 * c2 + e2, e1 * b2 + f1 * d2 + f2)


def _map_rect(m: _Affine, rect: _Rect) -> _Rect:
    a, b, c, d, e, f = m
    xs, ys = [], []
    for x, y in ((rect[0], rect[1]), (rect[0], rect[3]), (rect[2], rect[1]), (rect[2], rect[3])):
        xs.append(a * x + c * y + e)
        ys.append(b * x + d * y + f)
    return (min(xs), min(ys), max(xs), max(ys))


def _intersect(a: _Rect | None, b: _Rect | None) -> _Rect | None:
    if a is None or b is None:
        return b if a is None else a
    return (max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3]))


def _clip_rect(obj: object) -> _Rect | None:
    """Bounding box of a page object's clip path (its own space), None without a clip.

    A clip path is the intersection of its paths, so the boxes are intersected;
    control points are included, which can only make the box larger.
    """
    clip = pdfium_c.FPDFPageObj_GetClipPath(obj)
    if not clip:
        return None
    rect: _Rect | None = None
    x, y = ctypes.c_float(), ctypes.c_float()
    for p in range(pdfium_c.FPDFClipPath_CountPaths(clip)):
        xs, ys = [], []
        for s in range(pdfium_c.FPDFClipPath_CountPathSegments(clip, p)):
            segment = pdfium_c.FPDFClipPath_GetPathSegment(clip, p, s)
            if segment and pdfium_c.FPDFPathSegment_GetPoint(segment, ctypes.byref(x), ctypes.byref(y)):
                xs.append(x.value)
                ys.append(y.value)
        if xs:
            rect = _intersect(rect, (min(xs), min(ys), max(xs), max(ys)))
    return rect


# PDFDocEncoding 0x80-0xA0 (PDF 32000 annex D; PDFium's table); the rest of
# 0x00-0xFF is Latin-1 for the purpose here.
_PDFDOC_HIGH = (
    0x2022, 0x2020, 0x2021, 0x2026, 0x2014, 0x2013, 0x0192, 0x2044, 0x2039, 0x203A, 0x2212,
    0x2030, 0x201E, 0x201C, 0x201D, 0x2018, 0x2019, 0x201A, 0x2122, 0xFB01, 0xFB02, 0x0141,
    0x0152, 0x0160, 0x0178, 0x017D, 0x0131, 0x0142, 0x0153, 0x0161, 0x017E, 0xFFFD, 0x20AC,
)
# U+FFFD (0x9F is undefined) is not mapped back: it stays a replacement character.
_PDFDOC_BYTE = {code: 0x80 + i for i, code in enumerate(_PDFDOC_HIGH) if code != 0xFFFD}


def _utf8_like_mupdf(text: str) -> str:
    """A metadata string as MuPDF reads it: UTF-8 bytes without a BOM are UTF-8.

    PDFium decodes a string without a UTF-16 BOM as PDFDocEncoding, so the
    UTF-8 bytes some producers write ("G\\303\\274rhan") come out as
    "GÃ¼rhan". MuPDF decodes such a string as UTF-8 when it is valid UTF-8.
    The PDFDocEncoding decode is undone here and, when the bytes are valid
    UTF-8, they are decoded as such; anything else is returned unchanged.
    """
    if text.isascii():
        return text
    raw = bytearray()
    for ch in text:
        code = ord(ch)
        if code < 0x80 or 0xA1 <= code <= 0xFF:
            raw.append(code)
        elif code in _PDFDOC_BYTE:
            raw.append(_PDFDOC_BYTE[code])
        else:
            return text  # not a PDFDocEncoding decode (a UTF-16 string)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return text


# --------------------------------------------------------------------------
# Bold style bit of an embedded font program (what FreeType gives MuPDF)
# --------------------------------------------------------------------------

_CFF_STD_BOLD_SIDS = {383: "Black", 384: "Bold"}  # CFF standard strings
_CFF_STD_STRINGS = 391
_T1_WEIGHT_RE = re.compile(rb"/Weight\s*\(([^)]*)\)")


def _is_bold_style(name: bytes | str | None) -> bool:
    if isinstance(name, bytes):
        name = name.decode("latin-1", errors="replace")
    return name in ("Bold", "Black")


def _sfnt_bold(data: bytes) -> bool | None:
    """TrueType / OpenType: OS/2 fsSelection bit 5, else head macStyle bit 0 (FreeType's rule)."""
    if len(data) < 12:
        return None
    (num_tables,) = struct.unpack_from(">H", data, 4)
    tables: dict[bytes, tuple[int, int]] = {}
    for i in range(num_tables):
        pos = 12 + 16 * i
        if pos + 16 > len(data):
            return None
        tag = data[pos:pos + 4]
        offset, length = struct.unpack_from(">II", data, pos + 8)
        tables[tag] = (offset, length)
    os2 = tables.get(b"OS/2")
    if os2 is not None and os2[1] >= 64 and os2[0] + 64 <= len(data):
        (selection,) = struct.unpack_from(">H", data, os2[0] + 62)
        return bool(selection & 0x20)
    head = tables.get(b"head")
    if head is not None and head[1] >= 46 and head[0] + 46 <= len(data):
        (mac_style,) = struct.unpack_from(">H", data, head[0] + 44)
        return bool(mac_style & 1)
    return None


def _cff_index(data: bytes, pos: int) -> tuple[list[bytes], int]:
    """The entries of the CFF INDEX at ``pos`` and the position after it."""
    (count,) = struct.unpack_from(">H", data, pos)
    if count == 0:
        return [], pos + 2
    off_size = data[pos + 2]
    base = pos + 3
    offsets = [
        int.from_bytes(data[base + i * off_size: base + (i + 1) * off_size], "big")
        for i in range(count + 1)
    ]
    start = base + (count + 1) * off_size - 1  # offsets are 1-based
    return [data[start + offsets[i]: start + offsets[i + 1]] for i in range(count)], start + offsets[-1]


def _cff_top_dict(raw: bytes) -> dict[int, list[float]]:
    """Operator -> operands of a CFF Top DICT (only integers matter here)."""
    out: dict[int, list[float]] = {}
    operands: list[float] = []
    i = 0
    while i < len(raw):
        b0 = raw[i]
        if b0 <= 21:  # operator
            op = 1200 + raw[i + 1] if b0 == 12 else b0
            i += 2 if b0 == 12 else 1
            out[op] = operands
            operands = []
        elif b0 == 28:
            operands.append(struct.unpack_from(">h", raw, i + 1)[0])
            i += 3
        elif b0 == 29:
            operands.append(struct.unpack_from(">i", raw, i + 1)[0])
            i += 5
        elif b0 == 30:  # real: skip nibbles up to the 0xf terminator
            i += 1
            while i < len(raw) and (raw[i] & 0x0F) != 0x0F and (raw[i] >> 4) != 0x0F:
                i += 1
            i += 1
            operands.append(0.0)
        elif 32 <= b0 <= 246:
            operands.append(b0 - 139)
            i += 1
        elif 247 <= b0 <= 250:
            operands.append((b0 - 247) * 256 + raw[i + 1] + 108)
            i += 2
        elif 251 <= b0 <= 254:
            operands.append(-(b0 - 251) * 256 - raw[i + 1] - 108)
            i += 2
        else:
            i += 1
    return out


def _cff_bold(data: bytes) -> bool | None:
    """Bare CFF (FontFile3 /Type1C): Top DICT Weight "Bold"/"Black", else the style
    left of FullName after the FamilyName starts with Bold/Black (FreeType's rule)."""
    header_size = data[2]
    _, pos = _cff_index(data, header_size)  # Name INDEX
    top, pos = _cff_index(data, pos)
    strings, _ = _cff_index(data, pos)
    if not top:
        return None
    entries = _cff_top_dict(top[0])

    def sid_string(op: int) -> str | None:
        operands = entries.get(op)
        if not operands:
            return None
        sid = int(operands[-1])
        if sid >= _CFF_STD_STRINGS:
            index = sid - _CFF_STD_STRINGS
            return strings[index].decode("latin-1") if index < len(strings) else None
        return _CFF_STD_BOLD_SIDS.get(sid, "")

    if _is_bold_style(sid_string(4)):  # Weight
        return True
    full, family = sid_string(2), sid_string(3)  # FullName, FamilyName
    if full and family:
        f, g = 0, 0
        while f < len(full) and g < len(family):
            if full[f] == family[g]:
                f, g = f + 1, g + 1
            elif full[f] in " -":
                f += 1
            elif family[g] in " -":
                g += 1
            else:
                break
        if g == len(family):
            style = full[f:].lstrip(" -")
            return style.startswith(("Bold", "Black"))
    return False


def font_program_bold(data: bytes) -> bool | None:
    """The bold style bit FreeType reads from an embedded font program, None if unknown.

    TrueType / OpenType (``FontFile2``, ``FontFile3 /OpenType``): OS/2 ``fsSelection``
    bit 5, or ``head.macStyle`` bit 0 without an OS/2 table. Bare CFF (``FontFile3
    /Type1C``): Top DICT ``Weight`` is "Bold" or "Black" (or FullName's style part
    starts with one of them). Type 1 (``FontFile``): ``/Weight (Bold)`` or ``(Black)``.
    """
    try:
        if data[:4] in (b"\x00\x01\x00\x00", b"true", b"OTTO", b"typ1"):
            return _sfnt_bold(data)
        if len(data) > 4 and data[0] == 1 and data[2] >= 4:  # CFF major version 1
            return _cff_bold(data)
        if data[:2] == b"%!" or data[:2] == b"\x80\x01":
            match = _T1_WEIGHT_RE.search(data[:65536])
            return _is_bold_style(match.group(1)) if match else False
    except (struct.error, IndexError, ValueError):
        return None
    return None


# --------------------------------------------------------------------------
# Characters -> lines -> blocks
# --------------------------------------------------------------------------


@dataclass(slots=True)
class _Char:
    """One character in page coordinates (points, y downward, unrotated)."""

    text: str
    x: float  # origin
    y: float
    left: float  # loose box
    top: float
    right: float
    bottom: float
    size: float
    style: tuple[str, float, bool]  # font name, size, bold: one span per style run
    dx: float  # unit writing direction
    dy: float
    obj: int  # address of the text object
    advance: float  # glyph advance along the writing direction
    extent: float  # loose box extent along the writing direction (>= advance)


@dataclass
class _TextLine:
    chars: list[tuple[str, tuple[str, float, bool]]] = field(default_factory=list)
    x0: float = math.inf
    y0: float = math.inf
    x1: float = -math.inf
    y1: float = -math.inf

    def add(self, text: str, style: tuple[str, float, bool], box: tuple[float, ...] | None) -> None:
        self.chars.append((text, style))
        if box is not None:
            left, top, right, bottom = box
            self.x0, self.y0 = min(self.x0, left), min(self.y0, top)
            self.x1, self.y1 = max(self.x1, right), max(self.y1, bottom)

    @property
    def text(self) -> str:
        return "".join(ch for ch, _ in self.chars)


@dataclass
class _Block:
    lines: list[_TextLine] = field(default_factory=list)

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        return (
            min(ln.x0 for ln in self.lines), min(ln.y0 for ln in self.lines),
            max(ln.x1 for ln in self.lines), max(ln.y1 for ln in self.lines),
        )


def _layout(chars: list[_Char]) -> list[_Block]:
    """Group characters (content order) into MuPDF-like lines and blocks."""
    blocks: list[_Block] = []
    line: _TextLine | None = None
    prev: _Char | None = None
    start: _Char | None = None  # first character of the current line
    pen_x = pen_y = 0.0
    for c in chars:
        box = (c.left, c.top, c.right, c.bottom)
        if (
            prev is not None and line is not None and c.obj == prev.obj
            and abs(c.x - prev.x) < 1e-3 and abs(c.y - prev.y) < 1e-3
            and abs(c.right - prev.right) < 1e-3
        ):
            # One ligature glyph split into letters: the pen moves by the glyph.
            line.add(c.text, c.style, box)
            pen_x, pen_y = c.x + c.extent * c.dx, c.y + c.extent * c.dy
            continue
        new_block = new_line = add_space = False
        along = 0.0
        if line is None or prev is None or start is None:
            new_block = True
        elif abs(c.dx - prev.dx) > 1e-3 or abs(c.dy - prev.dy) > 1e-3:
            new_block = True  # writing direction changed
        else:
            size = max(c.size, MIN_SIZE)
            step_x, step_y = c.x - pen_x, c.y - pen_y
            along = (step_x * prev.dx + step_y * prev.dy) / size
            across = (step_y * prev.dx - step_x * prev.dy) / size
            if abs(across) < BASE_MAX_DIST:
                if along >= SPACE_MAX_DIST or along < -SPACE_MAX_DIST:
                    new_line = True  # a column gap or a jump back: same block
                elif along >= SPACE_DIST:
                    add_space = prev.text != " "
            elif abs(across) > PARAGRAPH_DIST:
                new_block = True
            else:
                new_line = True
                indent = (c.x - start.x) * prev.dx + (c.y - start.y) * prev.dy
                new_block = c.obj != prev.obj and indent > INDENT_NEW_BLOCK
        if new_block:
            blocks.append(_Block())
        if new_block or new_line:
            line = _TextLine()
            blocks[-1].lines.append(line)
            start = c
        assert line is not None
        if add_space:
            # MuPDF marks a space it inserts for a gap wider than
            # SYNTHETIC_SPACE_DIST as synthetic: a span of its own, which the
            # whitespace-span filter then drops (the words join in page_lines).
            line.add(" ", _OWN_SPAN if along > SYNTHETIC_SPACE_DIST else c.style, None)
        line.add(c.text, c.style, box)
        prev = c
        pen_x, pen_y = c.x + c.advance * c.dx, c.y + c.advance * c.dy
    return blocks


def _finish_line(line: _TextLine) -> Line | None:
    """A ``pdfio.Line`` from one line's spans (same rules as the MuPDF-based backend before it)."""
    spans: list[tuple[str, tuple[str, float, bool]]] = []
    for ch, style in line.chars:
        if spans and spans[-1][1] == style:
            spans[-1] = (spans[-1][0] + ch, style)
        else:
            spans.append((ch, style))
    spans = [s for s in spans if s[0].strip()]
    if not spans:
        return None
    big = max(style[1] for _, style in spans)
    while (
        len(spans) > 1
        and spans[-1][1][1] < FOOTNOTE_SIZE_RATIO * big
        and not any(ch.isalpha() for ch in spans[-1][0])
    ):
        spans = spans[:-1]
    weight: Counter[float] = Counter()
    for text, style in spans:
        weight[round(style[1] * 2) / 2] += len(text.strip())
    size = max(weight.items(), key=lambda item: (item[1], item[0]))[0]
    bold = sum(len(t) for t, s in spans if s[2]) * 2 > sum(len(t) for t, _ in spans)
    text = clean_line("".join(t for t, _ in spans))
    return Line(text, size, bold, line.y0, line.y1) if text else None


# --------------------------------------------------------------------------
# The document
# --------------------------------------------------------------------------


@dataclass
class _PageData:
    blocks: list[_Block]

    @property
    def text(self) -> str:
        return "".join(line.text + "\n" for block in self.blocks for line in block.lines)

    def lines(self) -> list[Line]:
        ordered = sorted(self.blocks, key=lambda b: (b.bbox[3], b.bbox[0]))
        result = []
        for block in ordered:
            for line in block.lines:
                finished = _finish_line(line)
                if finished is not None:
                    result.append(finished)
        return result


class _PdfiumDocument(PdfDocument):
    """An open PDF on PDFium (raw API; all calls under ``_LOCK``)."""

    def __init__(self, handle: object, path: Path) -> None:
        self._doc = handle
        self._path = path
        self._closed = False
        self._pages: dict[int, _PageData] = {}
        self._flat_doc: object | None = None  # second handle for flattening annotations
        self._fonts: dict[int, tuple[str, bool]] = {}
        self._widths: dict[tuple[int, int], float | None] = {}

    # -- document ---------------------------------------------------------

    def _check(self, index: int | None = None) -> None:
        if self._closed:
            raise ValueError("document closed")
        if index is not None:
            count = pdfium_c.FPDF_GetPageCount(self._doc)
            if not 0 <= index < count:
                raise IndexError(f"page {index} out of range (0..{count - 1})")

    @property
    def metadata(self) -> dict[str, str]:
        with _LOCK:
            self._check()
            version = ctypes.c_int(0)
            meta = {"format": ""}
            if pdfium_c.FPDF_GetFileVersion(self._doc, ctypes.byref(version)):
                meta["format"] = f"PDF {version.value // 10}.{version.value % 10}"
            for key, tag in _META_KEYS:
                meta[key] = self._meta_text(tag)
            meta["encryption"] = ""
            return meta

    def _meta_text(self, tag: bytes) -> str:
        size = pdfium_c.FPDF_GetMetaText(self._doc, tag, None, 0)
        if size <= 2:
            return ""
        buffer = ctypes.create_string_buffer(size)
        pdfium_c.FPDF_GetMetaText(self._doc, tag, buffer, size)
        return _utf8_like_mupdf(buffer.raw[: size - 2].decode("utf-16-le", errors="replace"))

    @property
    def page_count(self) -> int:
        with _LOCK:
            self._check()
            return int(pdfium_c.FPDF_GetPageCount(self._doc))

    def close(self) -> None:
        with _LOCK:
            if not self._closed:
                self._closed = True
                pdfium_c.FPDF_CloseDocument(self._doc)
                if self._flat_doc:
                    pdfium_c.FPDF_CloseDocument(self._flat_doc)
                self._flat_doc = None

    # -- pages ------------------------------------------------------------

    def _load_page(self, index: int) -> object:
        page = pdfium_c.FPDF_LoadPage(self._doc, index)
        if not page:
            raise ExtractError(f"Cannot read page {index + 1} of PDF {self._path}")
        return page

    def page_width(self, index: int) -> float:
        with _LOCK:
            self._check(index)
            page = self._load_page(index)
            try:
                return float(pdfium_c.FPDF_GetPageWidthF(page))
            finally:
                pdfium_c.FPDF_ClosePage(page)

    def page_height(self, index: int) -> float:
        with _LOCK:
            self._check(index)
            page = self._load_page(index)
            try:
                return float(pdfium_c.FPDF_GetPageHeightF(page))
            finally:
                pdfium_c.FPDF_ClosePage(page)

    def page_text(self, index: int) -> str:
        return self._page_data(index).text

    def page_lines(self, index: int) -> list[Line]:
        return self._page_data(index).lines()

    def _page_data(self, index: int) -> _PageData:
        with _LOCK:
            self._check(index)
            if index not in self._pages:
                page = self._load_page(index)
                # The visible box is taken BEFORE flattening: FPDFPage_Flatten
                # resets it to the crop box (a MediaBox inside a larger CropBox
                # then let printer's slug lines outside the page through).
                box = pdfium_c.FS_RECTF()
                if not pdfium_c.FPDF_GetPageBoundingBox(page, box):
                    box = None
                if pdfium_c.FPDFPage_GetAnnotCount(page) > 0:
                    # MuPDF extracts the text of annotation appearances (after the
                    # page content); PDFium's text page only reads the content, so
                    # the annotations are flattened into it, in memory only and in
                    # a second handle of the file: flattening rewrites the page's
                    # boxes, which would change page_width / page_height /
                    # render_page of this document afterwards.
                    flat = self._flattened_page(index)
                    if flat is not None:
                        pdfium_c.FPDF_ClosePage(page)
                        page = flat
                try:
                    chars = self._read_chars(page, box) if box is not None else []
                    self._pages[index] = _PageData(_layout(chars))
                finally:
                    pdfium_c.FPDF_ClosePage(page)
            return self._pages[index]

    def _flattened_page(self, index: int) -> object | None:
        """Page ``index`` of a private second handle, annotations flattened (None if not possible)."""
        if self._flat_doc is None:
            self._flat_doc = pdfium_c.FPDF_LoadDocument((str(self._path) + "\x00").encode("utf-8"), None)
            if not self._flat_doc:
                self._flat_doc = 0  # cannot reopen: read without flattening
        if not self._flat_doc:
            return None
        page = pdfium_c.FPDF_LoadPage(self._flat_doc, index)
        if not page:
            return None
        if pdfium_c.FPDFPage_Flatten(page, pdfium_c.FLAT_NORMALDISPLAY) == pdfium_c.FLATTEN_SUCCESS:
            pdfium_c.FPDF_ClosePage(page)
            page = pdfium_c.FPDF_LoadPage(self._flat_doc, index)
        return page or None

    def _object_order(self, page: object) -> tuple[dict[int, int], dict[int, _Rect | None]]:
        """Text object address -> (position in content-stream order, clip rectangle).

        Forms are walked in place. The clip rectangle (page space, PDF y-up) is
        the bounding box of the object's clip path, intersected with those of the
        forms around it, all mapped through the form matrices; None = no clip.
        """
        order: dict[int, int] = {}
        clips: dict[int, _Rect | None] = {}
        matrix = pdfium_c.FS_MATRIX()

        def walk(count: int, get: object, owner: object, to_page: _Affine, outer: _Rect | None) -> None:
            for i in range(count):
                obj = get(owner, i)  # type: ignore[operator]
                kind = pdfium_c.FPDFPageObj_GetType(obj)
                if kind not in (pdfium_c.FPDF_PAGEOBJ_TEXT, pdfium_c.FPDF_PAGEOBJ_FORM):
                    continue
                own = _clip_rect(obj)
                clip = _intersect(outer, None if own is None else _map_rect(to_page, own))
                if kind == pdfium_c.FPDF_PAGEOBJ_TEXT:
                    order[_address(obj)] = len(order)
                    clips[_address(obj)] = clip
                    continue
                inner = to_page
                if pdfium_c.FPDFPageObj_GetMatrix(obj, matrix):
                    inner = _compose(to_page, (matrix.a, matrix.b, matrix.c, matrix.d, matrix.e, matrix.f))
                walk(pdfium_c.FPDFFormObj_CountObjects(obj), pdfium_c.FPDFFormObj_GetObject, obj,
                     inner, clip)

        walk(pdfium_c.FPDFPage_CountObjects(page), pdfium_c.FPDFPage_GetObject, page,
             (1.0, 0.0, 0.0, 1.0, 0.0, 0.0), None)
        return order, clips

    def _font(self, obj: object) -> tuple[str, bool]:
        """(base font name, bold) of a text object's font, cached per font."""
        font = pdfium_c.FPDFTextObj_GetFont(obj)
        key = _address(font)
        if key not in self._fonts:
            name = ""
            if font:
                size = pdfium_c.FPDFFont_GetBaseFontName(font, None, 0)
                if size > 1:
                    buffer = ctypes.create_string_buffer(size)
                    pdfium_c.FPDFFont_GetBaseFontName(font, buffer, size)
                    name = buffer.raw[: size - 1].decode("utf-8", errors="replace")
            flags = pdfium_c.FPDFFont_GetFlags(font) if font else 0
            # FPDFFont_GetWeight is not used: PDFium derives it from the
            # descriptor's StemV (a regular CMR10 reports 744, a LiberationSans-
            # Bold 585), which made whole documents bold.
            bold = (
                bool(_BOLD_NAME_RE.search(name))
                or (flags > 0 and bool(flags & FORCE_BOLD_FLAG))
                or (bool(font) and self._program_bold(font))
            )
            self._fonts[key] = (name, bold)
        return self._fonts[key]

    @staticmethod
    def _program_bold(font: object) -> bool:
        """The bold style bit of the font's embedded program (False if not embedded)."""
        if not pdfium_c.FPDFFont_GetIsEmbedded(font):
            return False
        size = ctypes.c_size_t(0)
        if not pdfium_c.FPDFFont_GetFontData(font, None, 0, ctypes.byref(size)) or not size.value:
            return False
        buffer = (ctypes.c_uint8 * size.value)()
        if not pdfium_c.FPDFFont_GetFontData(font, buffer, size.value, ctypes.byref(size)):
            return False
        return font_program_bold(bytes(buffer)[: size.value]) is True

    def _glyph_width(self, font: object, code: int) -> float | None:
        """Advance of ``code`` in ``font`` per point of font size (None if unknown)."""
        key = (_address(font), code)
        if key not in self._widths:
            width = ctypes.c_float(0.0)
            ok = pdfium_c.FPDFFont_GetGlyphWidth(font, code, 1000.0, ctypes.byref(width))
            self._widths[key] = width.value / 1000.0 if ok and width.value > 0 else None
        return self._widths[key]

    def _read_chars(self, page: object, box: object) -> list[_Char]:
        """The page's characters in content-stream order, page coordinates.

        ``box`` is the page's visible box (``FPDF_GetPageBoundingBox``) as read
        before any flattening.
        """
        # Unrotated frame, origin at the visible box's top-left, y downward.
        page_left, page_top, page_right, page_bottom = box.left, box.top, box.right, box.bottom
        textpage = pdfium_c.FPDFText_LoadPage(page)
        if not textpage:
            return []
        try:
            order, clips = self._object_order(page)
            count = pdfium_c.FPDFText_CountChars(textpage)
            loose = pdfium_c.FS_RECTF()
            matrix = pdfium_c.FS_MATRIX()
            ox, oy = ctypes.c_double(), ctypes.c_double()
            glyph_box = tuple(ctypes.c_double() for _ in range(4))  # left, right, bottom, top
            objects: dict[int, tuple[float, tuple[str, float, bool], float, float, object, float]] = {}
            keyed: list[tuple[int, int, _Char]] = []
            last_order = -1
            # Previous kept character: (object, raw origin x, y, glyph left, char, glyph box).
            last: tuple[int, float, float, float, _Char, tuple[float, ...]] | None = None
            for i in range(count):
                if pdfium_c.FPDFText_IsGenerated(textpage, i) == 1:
                    continue  # PDFium's own spaces and line breaks
                code = pdfium_c.FPDFText_GetUnicode(textpage, i)
                text = chr(code)
                if text == _HYPHEN_MARK and pdfium_c.FPDFText_IsHyphen(textpage, i) == 1:
                    # Only PDFium's own line-end hyphen mark; a real glyph that
                    # maps to U+0002 (a symbol font without ToUnicode) stays
                    # U+0002, as with MuPDF (the DOI regex stops at it).
                    text = "-"
                if text in "\r\n":
                    continue
                obj = pdfium_c.FPDFText_GetTextObject(textpage, i)
                key = _address(obj)
                if key not in objects:
                    if not pdfium_c.FPDFText_GetMatrix(textpage, i, matrix):
                        matrix.a, matrix.b, matrix.c, matrix.d = 1.0, 0.0, 0.0, 1.0
                    scale = math.sqrt(abs(matrix.a * matrix.d - matrix.b * matrix.c))
                    font_size = pdfium_c.FPDFText_GetFontSize(textpage, i)
                    size = font_size * scale
                    name, bold = self._font(obj) if obj else ("", False)
                    norm = math.hypot(matrix.a, matrix.b) or 1.0
                    # PDF space is y-up; the page frame is y-down. ``norm`` also
                    # scales a glyph advance (text space) to page points.
                    font = pdfium_c.FPDFTextObj_GetFont(obj) if obj else None
                    objects[key] = (size, (name, size, bold),
                                    matrix.a / norm, -matrix.b / norm, font, font_size * norm)
                size, style, dir_x, dir_y, font, advance_scale = objects[key]
                pdfium_c.FPDFText_GetCharOrigin(textpage, i, ctypes.byref(ox), ctypes.byref(oy))
                pdfium_c.FPDFText_GetCharBox(textpage, i, *(ctypes.byref(v) for v in glyph_box))
                g_left, g_right, g_bottom, g_top = (v.value for v in glyph_box)
                if g_right > g_left and g_top > g_bottom:
                    inside = (g_right > page_left and g_left < page_right
                              and g_top > page_bottom and g_bottom < page_top)
                else:  # no outline (a space): its origin decides
                    inside = page_left < ox.value < page_right and page_bottom < oy.value < page_top
                if not inside:
                    continue  # glyph entirely outside the page: MuPDF drops it
                clip = clips.get(key)
                if clip is not None:
                    if g_right > g_left and g_top > g_bottom:
                        visible = (g_right > clip[0] and g_left < clip[2]
                                   and g_top > clip[1] and g_bottom < clip[3])
                    else:
                        visible = clip[0] <= ox.value <= clip[2] and clip[1] <= oy.value <= clip[3]
                    if not visible:
                        continue  # entirely outside its clip path: MuPDF (TEXT_CLIP) drops it
                pdfium_c.FPDFText_GetLooseCharBox(textpage, i, loose)
                width, height = loose.right - loose.left, loose.top - loose.bottom
                extent = width if abs(dir_x) >= abs(dir_y) else height
                # The loose box reaches max(origin + advance, glyph's right edge),
                # so an overhanging glyph ("f") is wider than its advance; the
                # advance itself comes from the font's width for the character.
                same_spot = (
                    last is not None and last[0] == key
                    and abs(ox.value - last[1]) < 1e-3 and abs(oy.value - last[2]) < 1e-3
                )
                if (
                    same_spot and last is not None and text.isalpha()
                    and (last[4].text.isalpha() or last[4].text == _NO_UNICODE)
                    and min(g_right - g_left, g_top - g_bottom) < NO_OUTLINE * max(size, MIN_SIZE)
                    and all(abs(a - b) < 1e-3 for a, b in zip(last[5], (g_left, g_right, g_bottom, g_top)))
                ):
                    # Several letters from ONE glyph without an outline: a ToUnicode
                    # entry <FFFF> (e.g. CID 0, ".notdef", on HAL cover pages), which
                    # PDFium misreads as the font's first multi-letter entry ("ff").
                    # MuPDF reports U+FFFF for it; so does this backend.
                    last[4].text = _NO_UNICODE
                    continue
                glyph = self._glyph_width(font, ord(text)) if font else None
                advance = extent if glyph is None else min(extent, glyph * advance_scale)
                x, y = ox.value - page_left, page_top - oy.value
                # Text under an /ActualText marked-content span: PDFium gives
                # every replacement character the span's first origin, and a
                # "loose" box that is only the glyph's ink box. The advance then
                # comes from the font, and a character repeating the previous
                # one's origin (with a glyph box of its own, so not a ligature
                # split) is put where the previous one's advance ends, which is
                # where MuPDF (it ignores ActualText) has the glyph.
                box_only = (
                    abs(dir_y) < 1e-3 and g_right > g_left
                    and abs(loose.left - g_left) < 1e-3 and abs(loose.right - g_right) < 1e-3
                    and abs(loose.left - ox.value) > 1e-3
                )
                if box_only and glyph is not None:
                    advance = glyph * advance_scale
                if same_spot and last is not None and abs(g_left - last[3]) > 1e-3:
                    prev_char = last[4]
                    x = prev_char.x + prev_char.advance * dir_x
                    y = prev_char.y + prev_char.advance * dir_y
                char = _Char(
                    text=text, x=x, y=y,
                    left=loose.left - page_left, top=page_top - loose.top,
                    right=loose.right - page_left, bottom=page_top - loose.bottom,
                    size=size, style=style, dx=dir_x, dy=dir_y, obj=key,
                    advance=advance, extent=extent,
                )
                last = (key, ox.value, oy.value, g_left, char, (g_left, g_right, g_bottom, g_top))
                position = order.get(key, last_order)
                last_order = position
                keyed.append((position, i, char))
            keyed.sort(key=lambda item: (item[0], item[1]))
            return [char for _, _, char in keyed]
        finally:
            pdfium_c.FPDFText_ClosePage(textpage)

    # -- rendering --------------------------------------------------------

    def render_page(self, index: int, zoom: float) -> bytes:
        with _LOCK:
            self._check(index)
            page = self._load_page(index)
            try:
                width = pdfium_c.FPDF_GetPageWidthF(page)
                height = pdfium_c.FPDF_GetPageHeightF(page)
                pixels_x = max(1, math.ceil(width * zoom - RENDER_EPSILON))
                pixels_y = max(1, math.ceil(height * zoom - RENDER_EPSILON))
                bitmap = pdfium_c.FPDFBitmap_CreateEx(
                    pixels_x, pixels_y, pdfium_c.FPDFBitmap_BGR, None, 0
                )
                if not bitmap:
                    raise MemoryError(f"PDFium could not allocate a {pixels_x}x{pixels_y} bitmap")
                try:
                    pdfium_c.FPDFBitmap_FillRect(bitmap, 0, 0, pixels_x, pixels_y, 0xFFFFFFFF)
                    pdfium_c.FPDF_RenderPageBitmap(
                        bitmap, page, 0, 0, pixels_x, pixels_y, 0,
                        pdfium_c.FPDF_ANNOT | pdfium_c.FPDF_REVERSE_BYTE_ORDER,
                    )
                    stride = pdfium_c.FPDFBitmap_GetStride(bitmap)
                    raw = ctypes.string_at(pdfium_c.FPDFBitmap_GetBuffer(bitmap), stride * pixels_y)
                finally:
                    pdfium_c.FPDFBitmap_Destroy(bitmap)
            finally:
                pdfium_c.FPDF_ClosePage(page)
        return _png_rgb(raw, pixels_x, pixels_y, stride)


def _png_rgb(raw: bytes, width: int, height: int, stride: int) -> bytes:
    """Encode packed 8-bit RGB rows (``stride`` bytes apart) as a PNG."""
    row_bytes = width * 3
    rows = b"".join(
        b"\x00" + raw[row * stride : row * stride + row_bytes] for row in range(height)
    )

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)  # 8-bit RGB
    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows, 6)) + chunk(b"IEND", b"")
    )


def open_pdf(path: Path) -> PdfDocument:
    """Open ``path`` with PDFium; ``ExtractError`` as documented in ``pdfio``."""
    path = Path(path)
    with _LOCK:
        handle = pdfium_c.FPDF_LoadDocument((str(path) + "\x00").encode("utf-8"), None)
        if not handle:
            error = pdfium_c.FPDF_GetLastError()
            if error == pdfium_c.FPDF_ERR_PASSWORD:
                raise ExtractError(f"PDF is password protected: {path}")
            reason = _LOAD_ERRORS.get(error, f"PDFium error {error}")
            raise ExtractError(f"Cannot open PDF {path}: {reason}")
    return _PdfiumDocument(handle, path)


__all__ = ["open_pdf"]
