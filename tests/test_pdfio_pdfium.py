"""Tests for the pypdfium2 backend ``refdiver.pdfio_pdfium``.

PDFs are written by hand (``write_pdf`` below: base-14 fonts, exact content
streams), so the tests control content order and positions and do not need
reportlab. Backend tests with literal expectations (conventions of ``pdfio``:
sizes, y direction, reading order, hyphens, ligatures, rendering, errors), and
the rank-1 title guess for a synthetic set (one and two columns, large title,
JSTOR cover, split DOIs, ligatures, bold title, rotated, scanned, empty pages).
The expectations come from the comparison with the MuPDF-based backend that
this one replaced; that comparison is not repeated here.

The whole file skips, with the reason shown, when pypdfium2 is not installed.
"""

from __future__ import annotations

import re

import struct
import threading
import zlib
from pathlib import Path

import pytest

pytest.importorskip(
    "pypdfium2",
    reason="pypdfium2 is not installed (pip install -r requirements.txt); "
    "the pdfium backend tests need it",
)

from refdiver import pdfio  # noqa: E402
from refdiver.extract import extract_pdf  # noqa: E402
from refdiver.ocr import MAX_IMAGE_SIDE, OCR_DPI, OcrLine, ocr_first_page  # noqa: E402
from refdiver.pdfio import ExtractError  # noqa: E402

A4 = (595.0, 842.0)
# Helvetica advance widths (1/1000 em) of the letters used for same-line gaps.
HELVETICA = {"a": 556, "b": 556, "c": 500, "d": 556, "e": 556, "f": 278}

FONTS = {
    "F1": b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    "F2": b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>",
    "F3": b"<< /Type /Font /Subtype /Type1 /BaseFont /Times-Roman /Encoding /WinAnsiEncoding >>",
    # Codes 0x80 / 0x81 are the fi / fl ligature glyphs.
    "F4": b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding << /Type /Encoding "
    b"/BaseEncoding /WinAnsiEncoding /Differences [128 /fi /fl] >> >>",
}


# --------------------------------------------------------------------------
# A minimal PDF writer
# --------------------------------------------------------------------------


def t(x: float, y: float, text: str, size: float = 10.0, font: str = "F1",
      height: float = A4[1]) -> bytes:
    """One text object with its baseline at (x, y), y measured DOWN from the top."""
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    return (
        f"BT /{font} {size:g} Tf 1 0 0 1 {x:.3f} {height - y:.3f} Tm ({escaped}) Tj ET\n"
    ).encode("latin-1")


def width(text: str, size: float = 10.0) -> float:
    return sum(HELVETICA[ch] for ch in text) * size / 1000


def _pdf_string(value: str | bytes) -> bytes:
    """A literal string: ASCII as is, other text as UTF-16BE with a BOM, bytes verbatim."""
    if isinstance(value, bytes):
        raw = value
        return b"(" + raw.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)") + b")"
    try:
        raw = value.encode("ascii")
    except UnicodeEncodeError:
        return b"<FEFF" + value.encode("utf-16-be").hex().upper().encode() + b">"
    return b"(" + raw.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)") + b")"


def write_pdf(
    path: Path,
    pages: list[bytes],
    *,
    info: dict[str, str | bytes] | None = None,
    size: tuple[float, float] = A4,
    rotate: int = 0,
    cropbox: tuple[float, float, float, float] | None = None,
    image: bool = False,
    form: bytes | None = None,
    fonts: dict[str, bytes] | None = None,
    annotation: bytes | None = None,
    extra: list[bytes] | None = None,
) -> Path:
    """Write a PDF whose pages have the given content streams.

    ``image`` adds an 8x8 grey image XObject ``/Im1``; ``form`` a form
    XObject ``/Fm1`` with that content (both usable from every page);
    ``fonts`` adds font dictionaries to ``FONTS``; ``annotation`` puts a
    FreeText annotation whose appearance has that content on every page;
    ``extra`` objects (e.g. a font descriptor and font program) become
    objects 3, 4, ... so ``fonts`` can refer to them.
    """
    objects: list[bytes] = [b"", b"", *(extra or [])]  # catalog, page tree (filled in below)
    font_refs = []
    for name, font in {**FONTS, **(fonts or {})}.items():
        objects.append(font)
        font_refs.append(b"/%s %d 0 R" % (name.encode(), len(objects)))
    fonts = b"<< " + b" ".join(font_refs) + b" >>"
    xobjects = []
    if image:
        pixels = bytes(range(0, 256, 4))
        objects.append(
            b"<< /Type /XObject /Subtype /Image /Width 8 /Height 8 /ColorSpace /DeviceGray "
            b"/BitsPerComponent 8 /Length %d >>\nstream\n" % len(pixels) + pixels + b"\nendstream"
        )
        xobjects.append(b"/Im1 %d 0 R" % len(objects))
    if form is not None:
        objects.append(
            b"<< /Type /XObject /Subtype /Form /BBox [0 0 %g %g] /Resources << /Font %s >> "
            b"/Length %d >>\nstream\n" % (size[0], size[1], fonts, len(form)) + form + b"\nendstream"
        )
        xobjects.append(b"/Fm1 %d 0 R" % len(objects))
    resources = b"<< /Font " + fonts + (b" /XObject << " + b" ".join(xobjects) + b" >>" if xobjects else b"") + b" >>"
    annots = b""
    if annotation is not None:
        objects.append(
            b"<< /Type /XObject /Subtype /Form /BBox [0 0 %g %g] /Resources << /Font %s >> "
            b"/Length %d >>\nstream\n" % (size[0], size[1], fonts, len(annotation))
            + annotation + b"\nendstream"
        )
        objects.append(
            b"<< /Type /Annot /Subtype /FreeText /Rect [0 0 %g %g] /F 4 /Contents (note) "
            b"/DA (/F1 10 Tf 0 g) /AP << /N %d 0 R >> >>" % (size[0], size[1], len(objects))
        )
        annots = b" /Annots [%d 0 R]" % len(objects)
    kids = []
    for content in pages:
        objects.append(b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream")
        extra = (b" /Rotate %d" % rotate if rotate else b"") + annots
        if cropbox:
            extra += b" /CropBox [%g %g %g %g]" % cropbox
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %.4f %.4f]%s /Resources %s /Contents %d 0 R >>"
            % (size[0], size[1], extra, resources, len(objects))
        )
        kids.append(b"%d 0 R" % len(objects))
    objects[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects[1] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (b" ".join(kids), len(kids))
    info_ref = b""
    if info:
        objects.append(
            b"<< " + b" ".join(b"/" + k.encode() + b" " + _pdf_string(v) for k, v in info.items()) + b" >>"
        )
        info_ref = b" /Info %d 0 R" % len(objects)
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R%s >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1, info_ref, xref,
    )
    path.write_bytes(bytes(out))
    return path


def body(y: float, count: int, x: float = 72.0, step: float = 12.0, words: str = "") -> bytes:
    text = words or "Body text of the paper goes on here at normal size for a while"
    return b"".join(t(x, y + i * step, f"{text} {i}") for i in range(count))


# --------------------------------------------------------------------------
# The synthetic set
# --------------------------------------------------------------------------


def one_column(path: Path) -> Path:
    page1 = (
        t(72, 80, "Quantum Widgets In", 20, "F2") + t(72, 104, "Disordered Magnets", 20, "F2")
        + t(72, 140, "M. Curie and N. Bohr", 11) + body(180, 10)
        + t(72, 320, "doi:10.1000/one.col.2024", 9)
    )
    return write_pdf(path, [page1, body(80, 20)],
                     info={"Title": "Embedded Title Of This Paper", "Author": "M. Curie"})


def two_columns(path: Path, interleaved: bool = False) -> Path:
    head = (
        t(56, 70, "Elastic Response Of Layered", 18, "F1")
        + t(56, 92, "Granular Media Under Shear", 18, "F1")
        + t(56, 125, "A. Author, B. Author", 10)
    )
    left = [t(56, 180 + 12 * i, f"left column line {i} of body", 9) for i in range(20)]
    right = [t(310, 180 + 12 * i, f"right column line {i} of body", 9) for i in range(20)]
    right.append(t(310, 430, "https://doi.org/10.5555/two.col.7", 9))
    if interleaved:
        lines = [part for pair in zip(left, right) for part in pair] + right[len(left):]
    else:
        lines = left + right
    return write_pdf(path, [head + b"".join(lines)])


def large_title(path: Path) -> Path:
    page = (
        footnoted("A Large Title Of A Thesis", 28, "F3", 120)
        + t(72, 170, "Submitted by Someone Clever", 12, "F3") + body(220, 12)
    )
    return write_pdf(path, [page])


def jstor_cover(path: Path) -> Path:
    cover = (
        t(72, 90, "A Study Of Things In Places", 14) + t(72, 120, "Author(s): A. Person", 10)
        + t(72, 134, "Source: Journal of Studies, Vol. 3, No. 2 (1990), pp. 1-20", 10)
        + t(72, 148, "Published by: Some Press", 10)
        + t(72, 162, "Stable URL: https://www.jstor.org/stable/12345", 10)
        + t(72, 176, "Accessed: 01/01/2020 12:00", 10)
    )
    article = t(72, 90, "A Study Of Things In Places", 16) + body(140, 15)
    return write_pdf(path, [cover, article])


def split_dois(path: Path) -> Path:
    page = (
        t(72, 80, "Splitting Identifiers Across Lines", 18) + body(120, 4)
        + t(72, 200, "see doi:10.1000/abc-", 10) + t(72, 212, "def.ghi for details", 10)
        + t(72, 236, "and https://doi.org/10.1234/", 10) + t(72, 248, "xyz.5678 as well", 10)
    )
    return write_pdf(path, [page])


def ligatures(path: Path) -> Path:
    page = (
        t(72, 80, "Ef\x80cient \x81uid \x81ows", 20, "F4") + t(72, 104, "in of\x80ce pipes", 20, "F4")
        + body(150, 6) + t(72, 240, "the \x80rst \x81ow: doi:10.1000/lig.1", 10, "F4")
    )
    return write_pdf(path, [page])


def bold_title(path: Path) -> Path:
    page = t(72, 80, "A Bold Title Of Moderate Length", 10, "F2") + body(110, 25)
    return write_pdf(path, [page])


def rotated(path: Path) -> Path:
    page = t(72, 80, "Rotated Page Title Here", 20) + body(130, 8) + t(72, 250, "doi:10.1000/rot.90")
    return write_pdf(path, [page], rotate=90)


def scanned(path: Path) -> Path:
    return write_pdf(path, [b"q 450 0 0 700 70 70 cm /Im1 Do Q\n"], image=True)


def empty_pages(path: Path) -> Path:
    return write_pdf(path, [b"", b"", t(72, 80, "Late Title After Blank Pages", 20) + body(130, 6)])


def annotated(path: Path) -> Path:
    page = t(72, 120, "Annotated Paper Title Here", 18) + body(160, 6)
    return write_pdf(path, [page], annotation=t(300, 60, "a reader's note: doi:10.1000/note.1", 9))


SYNTHETIC = {
    "one_column": one_column,
    "two_columns": two_columns,
    "two_columns_interleaved": lambda p: two_columns(p, interleaved=True),
    "large_title": large_title,
    "jstor_cover": jstor_cover,
    "split_dois": split_dois,
    "ligatures": ligatures,
    "bold_title": bold_title,
    "rotated": rotated,
    "scanned": scanned,
    "empty_pages": empty_pages,
    "annotated": annotated,
}


@pytest.fixture(autouse=True)
def default_backend():
    """Every test starts and ends on the default backend."""
    pdfio.set_backend(pdfio.DEFAULT_BACKEND)
    yield
    pdfio.set_backend(pdfio.DEFAULT_BACKEND)


def with_pdfium(path: Path):
    pdfio.set_backend("pdfium")
    return pdfio.open_pdf(path)


def png_info(png: bytes) -> tuple[int, int, bytes]:
    """(width, height, decompressed scanlines) of an 8-bit RGB PNG; asserts validity."""
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    pos, chunks = 8, {}
    while pos < len(png):
        (length,) = struct.unpack(">I", png[pos:pos + 4])
        kind, data = png[pos + 4:pos + 8], png[pos + 8:pos + 8 + length]
        (crc,) = struct.unpack(">I", png[pos + 8 + length:pos + 12 + length])
        assert crc == zlib.crc32(kind + data)
        chunks[kind] = chunks.get(kind, b"") + data
        pos += 12 + length
    w, h, depth, colour, *_ = struct.unpack(">IIBBBBB", chunks[b"IHDR"])
    assert (depth, colour) == (8, 2) and b"IEND" in chunks
    rows = zlib.decompress(chunks[b"IDAT"])
    assert len(rows) == h * (1 + 3 * w)
    return w, h, rows


# --------------------------------------------------------------------------
# Backend tests (literal expectations)
# --------------------------------------------------------------------------


def test_backend_is_registered_lazily_and_selectable(tmp_path: Path) -> None:
    pdfio.set_backend("pdfium")
    assert pdfio.get_backend() == "pdfium"
    with pdfio.open_pdf(one_column(tmp_path / "a.pdf")) as doc:
        assert type(doc).__module__ == "refdiver.pdfio_pdfium"


def test_metadata_uses_the_documented_key_names(tmp_path: Path) -> None:
    pdf = write_pdf(tmp_path / "m.pdf", [t(72, 80, "x")],
                    info={"Title": "Ünïcode Title", "Author": "M. Curie", "Keywords": "a, b",
                          "Subject": "10.1000/in.subject"})
    with with_pdfium(pdf) as doc:
        meta = doc.metadata
    assert meta["title"] == "Ünïcode Title"
    assert (meta["author"], meta["keywords"], meta["subject"]) == ("M. Curie", "a, b", "10.1000/in.subject")
    assert meta["format"] == "PDF 1.4"
    assert {"creator", "producer", "creationDate", "modDate"} <= set(meta)
    assert all(isinstance(v, str) for v in meta.values())


def test_metadata_utf8_bytes_without_bom_read_as_mupdf_does(tmp_path: Path) -> None:
    # Real library (Elsevier): /Author (G\303\274rhan ...) is UTF-8
    # without a BOM. PDFium decodes it as PDFDocEncoding ("GÃ¼rhan"); MuPDF as
    # UTF-8. Bytes that are not valid UTF-8 stay PDFDocEncoding.
    pdf = write_pdf(tmp_path / "u8.pdf", [t(72, 80, "x")], info={
        "Author": "Gürhan Gürarslan".encode("utf-8"),
        "Title": b"Caf\xe9 \x84 na\xefve",  # PDFDocEncoding: e-acute, em dash, i-diaeresis
        "Subject": b"\xfe\xff" + "Ünïcode".encode("utf-16-be"),  # UTF-16BE with a BOM
    })
    with with_pdfium(pdf) as doc:
        meta = doc.metadata
    assert meta["author"] == "Gürhan Gürarslan"
    assert meta["title"] == "Café — naïve"
    assert meta["subject"] == "Ünïcode"


def test_missing_metadata_is_empty_strings(tmp_path: Path) -> None:
    with with_pdfium(write_pdf(tmp_path / "m.pdf", [t(72, 80, "x")])) as doc:
        assert doc.metadata["title"] == "" and None not in doc.metadata.values()


def test_page_size_and_rotation(tmp_path: Path) -> None:
    with with_pdfium(rotated(tmp_path / "r.pdf")) as doc:
        assert (doc.page_width(0), doc.page_height(0)) == (842.0, 595.0)  # rotated
        first = doc.page_lines(0)[0]
    # Text positions stay in the unrotated frame, like MuPDF's.
    assert first.text == "Rotated Page Title Here"
    assert 80 - 20 < first.top < 80 < first.bottom < 80 + 10


def test_cropbox_is_the_page_frame(tmp_path: Path) -> None:
    pdf = write_pdf(tmp_path / "c.pdf", [t(72, 100, "inside the crop box", height=792)],
                    size=(612, 792), cropbox=(10, 92, 500, 772))
    with with_pdfium(pdf) as doc:
        assert (doc.page_width(0), doc.page_height(0)) == (490.0, 680.0)
        line = doc.page_lines(0)[0]
    # Baseline at y = 100 from the media box top is 80 from the crop box top.
    assert line.top < 80 < line.bottom


def test_line_size_bold_and_downward_geometry(tmp_path: Path) -> None:
    with with_pdfium(one_column(tmp_path / "a.pdf")) as doc:
        lines = doc.page_lines(0)
    first, second, authors = lines[0], lines[1], lines[2]
    assert (first.text, first.size, first.bold) == ("Quantum Widgets In", 20.0, True)
    assert (authors.text, authors.size, authors.bold) == ("M. Curie and N. Bohr", 11.0, False)
    # y grows downward: baseline 80 lies inside the first line, which is above the second.
    assert first.top < 80 < first.bottom < second.top < 104 < second.bottom
    # Helvetica is not embedded, so PDFium measures the font it substitutes, which differs by
    # system (ascent + descent: 1.116 em on Windows, 1.189 em on Linux); one line, not two.
    assert 20 * 1.0 < first.bottom - first.top < 20 * 1.3


@pytest.mark.parametrize(("size", "expected"), [(10.3, 10.5), (10.2, 10.0), (10.7, 10.5), (10.8, 11.0)])
def test_sizes_are_rounded_to_half_points(tmp_path: Path, size: float, expected: float) -> None:
    with with_pdfium(write_pdf(tmp_path / "s.pdf", [t(72, 80, "Some line of text", size)])) as doc:
        assert doc.page_lines(0)[0].size == expected


def test_effective_size_includes_text_and_current_matrix(tmp_path: Path) -> None:
    content = (
        b"BT /F1 1 Tf 12 0 0 12 72 700 Tm (Scaled by Tm) Tj ET\n"
        b"q 2 0 0 2 0 0 cm BT /F1 9 Tf 1 0 0 1 36 300 Tm (Scaled by cm) Tj ET Q\n"
    )
    with with_pdfium(write_pdf(tmp_path / "m.pdf", [content])) as doc:
        sizes = {line.text: line.size for line in doc.page_lines(0)}
    assert sizes == {"Scaled by Tm": 12.0, "Scaled by cm": 18.0}


def test_dominant_size_weights_characters_and_ties_go_to_the_larger(tmp_path: Path) -> None:
    # 12 letters at 14 pt then 4 at 9 pt on one baseline; then a 4/4 tie (9 / 12 pt).
    big = "abcdefabcdef"
    content = (
        t(72, 80, big, 14) + t(72 + width(big, 14) + 1.8, 80, "abcd", 9)
        + t(72, 140, "abcd", 9) + t(72 + width("abcd", 9) + 0.3, 140, "abcd", 12)
    )
    with with_pdfium(write_pdf(tmp_path / "d.pdf", [content])) as doc:
        sizes = [(line.text, line.size) for line in doc.page_lines(0)]
    assert sizes == [("abcdefabcdef abcd", 14.0), ("abcdabcd", 12.0)]


def footnoted(title: str, size: float, font: str, y: float) -> bytes:
    """``title`` followed, in the same text block, by a raised footnote marker "1"."""
    return (
        f"BT /{font} {size:g} Tf 1 0 0 1 72 {A4[1] - y:.3f} Tm ({title}) Tj "
        f"/{font} {size / 2:g} Tf {size * 0.3:g} Ts (1) Tj 0 Ts ET\n"
    ).encode("latin-1")


def test_footnote_marker_is_left_out_of_text_and_size(tmp_path: Path) -> None:
    content = footnoted("A Title With A Footnote", 20, "F2", 100)
    with with_pdfium(write_pdf(tmp_path / "fn.pdf", [content])) as doc:
        assert [(ln.text, ln.size) for ln in doc.page_lines(0)] == [("A Title With A Footnote", 20.0)]


def bold_cases(path: Path) -> Path:
    """One line per bold rule case: name says bold / black / TeX bold, ForceBold, plain."""
    named = {
        "F5": b"<< /Type /Font /Subtype /Type1 /BaseFont /ABCDEF+Foo-Semibold >>",
        "F6": b"<< /Type /Font /Subtype /Type1 /BaseFont /Arial-Black >>",
        "F7": b"<< /Type /Font /Subtype /Type1 /BaseFont /XYZABC+CMBX12 >>",
        "F8": b"<< /Type /Font /Subtype /Type1 /BaseFont /F12 /FontDescriptor << /Type "
              b"/FontDescriptor /FontName /F12 /Flags 262176 /FontBBox [0 0 1000 1000] "
              b"/ItalicAngle 0 /Ascent 900 /Descent -200 /CapHeight 700 /StemV 80 >> >>",
    }
    return write_pdf(path, [
        t(72, 80, "semibold words", font="F5") + t(72, 120, "black words", font="F6")
        + t(72, 160, "tex bold words", font="F7") + t(72, 200, "forcebold words", font="F8")
        + t(72, 240, "plain words", font="F1"),
    ], fonts=named)


def test_bold_rule(tmp_path: Path) -> None:
    # A non-embedded "CMBX12" is NOT bold (checked against MuPDF 1.28; the
    # "CMBX" name rule disagreed with MuPDF); ForceBold is bold.
    with with_pdfium(bold_cases(tmp_path / "b.pdf")) as doc:
        bold = {line.text: line.bold for line in doc.page_lines(0)}
    assert bold == {"semibold words": True, "black words": False, "tex bold words": False,
                    "forcebold words": True, "plain words": False}


def _sfnt(tables: dict[bytes, bytes]) -> bytes:
    """A bare sfnt table directory with these tables (enough for the style parser)."""
    head = struct.pack(">IHHHH", 0x00010000, len(tables), 0, 0, 0)
    offset = 12 + 16 * len(tables)
    records, body = b"", b""
    for tag, data in tables.items():
        records += tag + struct.pack(">III", 0, offset + len(body), len(data))
        body += data
    return head + records + body


def _cff(weight_sid: int | None, strings: list[bytes] = ()) -> bytes:
    """A bare CFF header, Name, Top DICT (only Weight) and String INDEX."""

    def index(items: list[bytes]) -> bytes:
        if not items:
            return b"\x00\x00"
        offsets, pos = [1], 1
        for item in items:
            pos += len(item)
            offsets.append(pos)
        return struct.pack(">HB", len(items), 2) + b"".join(struct.pack(">H", o) for o in offsets) + b"".join(items)

    top = b"" if weight_sid is None else bytes([28]) + struct.pack(">h", weight_sid) + b"\x04"
    return b"\x01\x00\x04\x02" + index([b"F12"]) + index([top]) + index(list(strings))


def test_font_program_style_bit() -> None:
    # MuPDF (FreeType) reads bold from the embedded font program; the
    # backend reads the same bits from FPDFFont_GetFontData.
    from refdiver.pdfio_pdfium import font_program_bold

    os2 = lambda sel: bytes(62) + struct.pack(">H", sel) + bytes(34)  # noqa: E731
    head = lambda style: bytes(44) + struct.pack(">H", style) + bytes(8)  # noqa: E731
    assert font_program_bold(_sfnt({b"OS/2": os2(0x20), b"head": head(0)})) is True
    # With an OS/2 table, fsSelection decides (FreeType ignores macStyle then).
    assert font_program_bold(_sfnt({b"OS/2": os2(0x40), b"head": head(1)})) is False
    assert font_program_bold(_sfnt({b"head": head(1)})) is True  # old fonts: macStyle
    assert font_program_bold(_sfnt({b"head": head(2)})) is False  # italic only
    assert font_program_bold(_cff(384)) is True  # standard string "Bold"
    assert font_program_bold(_cff(383)) is True  # "Black"
    assert font_program_bold(_cff(390)) is False  # "Semibold" is not FreeType-bold
    assert font_program_bold(_cff(391, [b"Bold"])) is True  # custom string
    assert font_program_bold(_cff(391, [b"Medium"])) is False
    assert font_program_bold(_cff(None)) is False
    assert font_program_bold(b"%!PS-AdobeFont-1.0: F12\n/Weight (Bold) readonly def\n") is True
    assert font_program_bold(b"%!PS-AdobeFont-1.0: F12\n/Weight (Medium) readonly def\n") is False
    assert font_program_bold(b"\x00\x01\x00\x00\x00\x05") is None  # truncated
    assert font_program_bold(b"garbage") is None


def test_bold_from_the_embedded_program_not_from_pdfiums_weight(tmp_path: Path) -> None:
    # Real library: (1) bold title fonts whose names say nothing
    # ("TimesNewRomanBdMS", subset "F12"-style names) are bold only in the font
    # program, which MuPDF reads; (2) FPDFFont_GetWeight is derived from StemV
    # (a regular font reported 704 / 744), so a "weight >= 700" rule made whole
    # papers bold. Vera.ttf ships with reportlab (the test-time PDF library).
    reportlab = pytest.importorskip("reportlab", reason="the TrueType test font ships with reportlab")
    regular = (Path(reportlab.__file__).parent / "fonts" / "Vera.ttf").read_bytes()
    (tables,) = struct.unpack_from(">H", regular, 4)
    os2 = next(struct.unpack_from(">I", regular, 20 + 16 * i)[0] for i in range(tables)
               if regular[12 + 16 * i:16 + 16 * i] == b"OS/2")
    bold = bytearray(regular)
    struct.pack_into(">H", bold, os2 + 62, 0x20)  # fsSelection: BOLD only

    def embedded(program: bytes, stem_v: int, number: int) -> list[bytes]:
        return [
            b"<< /Length %d /Length1 %d >>\nstream\n" % (len(program), len(program)) + program
            + b"\nendstream",
            b"<< /Type /FontDescriptor /FontName /ABCDEF+F12 /Flags 32 /FontBBox [-183 -236 1287 928] "
            b"/ItalicAngle 0 /Ascent 928 /Descent -236 /CapHeight 729 /StemV %d /FontFile2 %d 0 R >>"
            % (stem_v, number),
        ]

    font = (b"<< /Type /Font /Subtype /TrueType /BaseFont /ABCDEF+F12 /Encoding /WinAnsiEncoding "
            b"/FontDescriptor %d 0 R >>")
    pdf = write_pdf(
        tmp_path / "embedded.pdf",
        [t(72, 80, "a bold program", font="F5") + t(72, 120, "a regular program", font="F6")],
        extra=embedded(bytes(bold), 80, 3) + embedded(regular, 160, 5),  # objects 3-6
        fonts={"F5": font % 4, "F6": font % 6},
    )
    with with_pdfium(pdf) as doc:
        bolds = {line.text: line.bold for line in doc.page_lines(0)}
    assert bolds == {"a bold program": True, "a regular program": False}


def test_actualtext_spans_keep_their_glyph_positions(tmp_path: Path) -> None:
    # Real library (Nature): "(NM) Tj" inside /ActualText <NM> and
    # "(M) Tj" inside /ActualText <M>. PDFium puts both replacement letters at
    # the span's first origin and gives ink-only boxes, so "NMR" split into
    # "NM" + "R" (two lines) and "Mar" read "M ar". MuPDF ignores ActualText.
    content = (
        b"BT /F1 24 Tf 1 0 0 1 72 700 Tm (morphology using ) Tj "
        b"/Span <</ActualText <FEFF004E004D>>> BDC (NM) Tj EMC (R) Tj ET\n"
        b"BT /F1 9 Tf 1 0 0 1 72 650 Tm (Received 6 ) Tj "
        b"/Span <</ActualText <FEFF004D>>> BDC (M) Tj EMC (ar 2012) Tj ET\n"
    )
    with with_pdfium(write_pdf(tmp_path / "at.pdf", [content])) as doc:
        assert doc.page_text(0) == "morphology using NMR\nReceived 6 Mar 2012\n"
        assert [line.text for line in doc.page_lines(0)] == ["morphology using NMR", "Received 6 Mar 2012"]


def test_content_order_not_pdfiums_left_to_right_order(tmp_path: Path) -> None:
    content = t(200, 100, "right") + t(72, 100, "left")
    with with_pdfium(write_pdf(tmp_path / "o.pdf", [content])) as doc:
        assert doc.page_text(0) == "right\nleft\n"  # PDFium alone says "left right"


def test_columns_are_never_joined_into_one_line(tmp_path: Path) -> None:
    with with_pdfium(two_columns(tmp_path / "i.pdf", interleaved=True)) as doc:
        texts = [line.text for line in doc.page_lines(0)]
        page = doc.page_text(0)
    assert "left column line 0 of body" in texts and "right column line 0 of body" in texts
    assert not any("left" in line and "right" in line for line in texts)
    assert "left column line 0 of body\nright column line 0 of body\n" in page  # content order


def test_columns_written_one_after_the_other_stay_in_order(tmp_path: Path) -> None:
    with with_pdfium(two_columns(tmp_path / "c.pdf")) as doc:
        page = doc.page_text(0)
    assert page.index("left column line 19") < page.index("right column line 0")
    assert "left column line 19 of body\nright column line 0 of body\n" in page


def test_gaps_on_a_baseline_make_spaces_or_new_lines(tmp_path: Path) -> None:
    abc = width("abc")
    content = b"".join(
        t(72, y, "abc") + t(72 + abc + gap * 10, y, "def")
        for y, gap in ((100, 0.1), (130, 0.2), (160, 0.5), (190, 1.2))
    ) + b"BT /F1 10 Tf 1 0 0 1 72 600 Tm [(abc) -500 (def)] TJ ET\n"
    with with_pdfium(write_pdf(tmp_path / "g.pdf", [content])) as doc:
        text = doc.page_text(0)
        lines = [line.text for line in doc.page_lines(0)]
    assert text.splitlines() == ["abcdef", "abc def", "abc def", "abc", "def", "abc def"]
    # A space MuPDF inserts for a gap of more than 0.3 em is a span of its own,
    # which page_lines drops (MuPDF does the same).
    assert lines == ["abcdef", "abc def", "abcdef", "abc", "def", "abcdef"]


def test_hyphen_at_line_end_is_kept_so_split_dois_join(tmp_path: Path) -> None:
    pdf = split_dois(tmp_path / "s.pdf")
    with with_pdfium(pdf) as doc:
        text = doc.page_text(0)
    assert "see doi:10.1000/abc-\ndef.ghi for details\n" in text
    assert "and https://doi.org/10.1234/\nxyz.5678 as well\n" in text
    pdfio.set_backend("pdfium")
    result = extract_pdf(pdf)
    assert [(c.doi, c.page, c.labeled) for c in result.candidates] == [
        ("10.1000/abc-def.ghi", 1, True), ("10.1234/xyz.5678", 1, True),
    ]


def test_a_real_u0002_glyph_after_a_doi_is_not_a_hyphen(tmp_path: Path) -> None:
    # Real library: a symbol-font glyph without a ToUnicode map that
    # PDFium reports as U+0002 ends the DOI line. Only PDFium's own line-end
    # hyphen mark (FPDFText_IsHyphen) may become "-"; this one stays U+0002, as
    # with MuPDF, so the DOI is not joined to the next line ("...123-1").
    fonts = {"F5": b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica "
                   b"/Encoding << /Type /Encoding /Differences [2 /g2] >> >>"}
    content = (
        t(72, 100, "Paper Title Words Here", 18)
        + b"BT /F1 10 Tf 1 0 0 1 72 702 Tm (DOI: 10.1000/abc.123) Tj /F5 10 Tf (\\002) Tj ET\n"
        + t(72, 160, "1 Introduction text")
    )
    pdf = write_pdf(tmp_path / "u2.pdf", [content], fonts=fonts)
    with with_pdfium(pdf) as doc:
        text = doc.page_text(0)
    # Windows keeps the glyph as U+0002; on Linux the substituted font has no such glyph
    # and PDFium drops it. Either way the line ends after the DOI and no hyphen appears.
    assert re.search(r"DOI: 10\.1000/abc\.123\x02?\n1 Introduction text\n", text), text
    assert "123-" not in text
    pdfio.set_backend("pdfium")
    assert [(c.doi, c.page, c.labeled) for c in extract_pdf(pdf).candidates] == [
        ("10.1000/abc.123", 1, True),
    ]
    # The real line-end hyphen is still written back (see split_dois).
    with with_pdfium(split_dois(tmp_path / "s.pdf")) as doc:
        assert "see doi:10.1000/abc-\ndef.ghi" in doc.page_text(0)


def test_a_glyph_mapped_to_ffff_stays_ffff(tmp_path: Path) -> None:
    # Real library (HAL cover page): the DOI is framed by a glyph whose
    # ToUnicode entry is <FFFF> (CID 0 there). PDFium misreads that entry as the
    # font's first multi-letter one ("ff": DOI "...188301ff", a different
    # string); MuPDF reports U+FFFF, and so must this backend.
    cmap = (
        b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap /CMapName /T def "
        b"/CMapType 2 def 1 begincodespacerange <00> <FF> endcodespacerange 2 beginbfchar "
        b"<01> <FFFF> <02> <00660066> endbfchar endcmap CMapName currentdict /CMap "
        b"defineresource pop end end"
    )
    pdf = write_pdf(
        tmp_path / "ffff.pdf",
        [b"BT /F5 10 Tf 1 0 0 1 72 700 Tm (Letters, 107, \\00110.1000/abc.1\\001.) Tj ET\n"
         + t(72, 200, "a real ligature: ef\x80cient", font="F4")],
        extra=[b"<< /Length %d >>\nstream\n" % len(cmap) + cmap + b"\nendstream"],  # object 3
        fonts={"F5": b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /ToUnicode 3 0 R >>"},
    )
    with with_pdfium(pdf) as doc:
        text = doc.page_text(0)
    assert text.startswith("Letters, 107, \uffff10.1000/abc.1\uffff.\n")
    assert "a real ligature: efficient\n" in text  # a ligature with an outline is still split
    pdfio.set_backend("pdfium")
    assert [c.doi for c in extract_pdf(pdf).candidates] == ["10.1000/abc.1\uffff"]


def test_ligatures_become_letters(tmp_path: Path) -> None:
    with with_pdfium(ligatures(tmp_path / "l.pdf")) as doc:
        lines = [line.text for line in doc.page_lines(0)]
        text = doc.page_text(0)
    assert lines[:2] == ["Efficient fluid flows", "in office pipes"]
    assert "Efficient fluid flows\n" in text  # PDFium splits the glyphs; MuPDF kept U+FB01


def test_text_inside_a_form_xobject_keeps_its_place(tmp_path: Path) -> None:
    content = t(72, 100, "before the form") + b"/Fm1 Do\n" + t(72, 400, "after the form")
    pdf = write_pdf(tmp_path / "f.pdf", [content], form=t(72, 250, "inside the form"))
    with with_pdfium(pdf) as doc:
        assert doc.page_text(0) == "before the form\ninside the form\nafter the form\n"


def test_annotation_text_follows_the_page_content(tmp_path: Path) -> None:
    pdf = annotated(tmp_path / "a.pdf")
    with with_pdfium(pdf) as doc:
        text = doc.page_text(0)
        assert png_info(doc.render_page(0, 0.5))[:2] == (298, 421)  # still renders
    assert text.startswith("Annotated Paper Title Here\n")
    assert text.endswith("a reader's note: doi:10.1000/note.1\n")
    assert pdf.read_bytes() == annotated(tmp_path / "again.pdf").read_bytes()  # file untouched


def test_flattening_annotations_keeps_the_page_box(tmp_path: Path) -> None:
    # Real library (a book cover): MediaBox inside a larger CropBox plus
    # an annotation. FPDFPage_Flatten resets the page's box to the crop box, which
    # let a printer's slug line above the MediaBox into the text and, as it
    # changes the document in memory, made page_height / render_page report the
    # crop box afterwards. Flattening now happens on a second handle.
    content = (t(72, 100, "inside the media box", height=600)
               + t(72, -40, "printer slug above the media box", height=600))
    pdf = write_pdf(tmp_path / "slug.pdf", [content], size=(400, 600), cropbox=(0, 0, 612, 792),
                    annotation=t(72, 300, "a note", height=600))
    with with_pdfium(pdf) as doc:
        assert doc.page_text(0) == "inside the media box\na note\n"
        assert (doc.page_width(0), doc.page_height(0)) == (400.0, 600.0)  # after page_text
        assert png_info(doc.render_page(0, 0.5))[:2] == (200, 300)


def test_characters_outside_the_page_are_dropped(tmp_path: Path) -> None:
    content = t(72, 100, "inside") + t(700, 100, "right of page") + t(72, -40, "above page")
    with with_pdfium(write_pdf(tmp_path / "x.pdf", [content])) as doc:
        assert doc.page_text(0) == "inside\n"


def test_characters_outside_their_clip_path_are_dropped(tmp_path: Path) -> None:
    # Real library (MDPI): a figure pasted as a whole manuscript page
    # in a form XObject, clipped to the figure; PDFium extracted the hidden
    # page text too (3-5x the words). MuPDF (TEXT_CLIP) drops characters that
    # lie entirely outside the clip; one that straddles the edge is kept.
    page = (
        b"q 50 600 300 100 re W n\n" + t(72, 842 - 650, "inside the page clip")
        + t(72, 842 - 597, "straddling the clip edge") + t(72, 842 - 400, "outside the page clip")
        + b"Q\n" + t(72, 842 - 100, "unclipped line") + b"q 1 0 0 1 0 -300 cm /Fm1 Do Q\n"
    )
    # The form is drawn 300 pt lower; its clip (form space y 400..450) is y 100..150 on the page.
    # The hidden line (form y 700, page y 400) is on the page and would be inside the clip if
    # the clip were not mapped through the form's matrix.
    form = (b"q 50 400 300 50 re W n\n" + t(72, 842 - 420, "inside the form clip")
            + t(72, 842 - 700, "outside the form clip") + b"Q\n")
    with with_pdfium(write_pdf(tmp_path / "clip.pdf", [page], form=form)) as doc:
        assert doc.page_text(0) == (
            "inside the page clip\nstraddling the clip edge\nunclipped line\ninside the form clip\n"
        )


def test_scanned_and_empty_pages_have_no_text(tmp_path: Path) -> None:
    with with_pdfium(scanned(tmp_path / "s.pdf")) as doc:
        assert (doc.page_text(0), doc.page_lines(0)) == ("", [])
    with with_pdfium(empty_pages(tmp_path / "e.pdf")) as doc:
        assert doc.page_text(0) == doc.page_text(1) == ""
        assert doc.page_lines(2)[0].text == "Late Title After Blank Pages"


def test_zero_page_document_opens(tmp_path: Path) -> None:
    with with_pdfium(write_pdf(tmp_path / "z.pdf", [])) as doc:
        assert doc.page_count == 0
    pdfio.set_backend("pdfium")
    assert extract_pdf(tmp_path / "z.pdf").page_count == 0


def test_render_is_an_rgb_png_with_mupdf_rounding(tmp_path: Path) -> None:
    content = b"1 0 0 rg 0 0 60 60 re f\n" + t(72, 80, "Red corner page")
    pdf = write_pdf(tmp_path / "r.pdf", [content])
    with with_pdfium(pdf) as doc:
        w, h, rows = png_info(doc.render_page(0, 1.0))
        assert (w, h) == (595, 842)
        # Bottom-left pixel is red (RGB order), top-left is white.
        bottom = rows[(h - 1) * (1 + 3 * w):]
        assert bottom[0] == 0 and tuple(bottom[1:4]) == (255, 0, 0)
        assert tuple(rows[1:4]) == (255, 255, 255)
        # 300 dpi on A4: 2479.17 x 3508.33 -> 2480 x 3509 (ceil, as MuPDF), not round().
        assert png_info(doc.render_page(0, 300 / 72))[:2] == (2480, 3509)
        assert png_info(doc.render_page(0, 2.0))[:2] == (1190, 1684)
    # Less than 0.001 pixel over a whole pixel is MuPDF's rounding tolerance.
    nearly = write_pdf(tmp_path / "n.pdf", [content], size=(595.0004, 842.0004))
    with with_pdfium(nearly) as doc:
        assert png_info(doc.render_page(0, 1.0))[:2] == (595, 842)
        assert png_info(doc.render_page(0, 0.5))[:2] == (298, 421)


def test_render_of_a_rotated_page_is_landscape(tmp_path: Path) -> None:
    with with_pdfium(rotated(tmp_path / "r.pdf")) as doc:
        assert png_info(doc.render_page(0, 0.5))[:2] == (421, 298)


def test_ocr_render_respects_the_zoom_cap(tmp_path: Path) -> None:
    pdf = write_pdf(tmp_path / "tall.pdf", [b"0 0 0 rg 10 10 50 50 re f\n"], size=(600, 10000))
    seen: dict[str, tuple[int, int]] = {}

    class Engine:
        name = "fake"

        def recognize(self, image_path: Path) -> list[OcrLine]:
            seen["size"] = png_info(image_path.read_bytes())[:2]
            return []

    pdfio.set_backend("pdfium")
    ocr_first_page(pdf, Engine())
    zoom = min(OCR_DPI / 72, MAX_IMAGE_SIDE / 10000)
    assert seen["size"] == (240, MAX_IMAGE_SIDE) == (round(600 * zoom), round(10000 * zoom))


def test_out_of_range_and_closed(tmp_path: Path) -> None:
    pdf = one_column(tmp_path / "a.pdf")
    with with_pdfium(pdf) as doc:
        for method in (doc.page_text, doc.page_lines, doc.page_height, doc.page_width):
            with pytest.raises(IndexError):
                method(2)
            with pytest.raises(IndexError):
                method(-1)
        with pytest.raises(IndexError):
            doc.render_page(2, 1.0)
    with pytest.raises(ValueError, match="closed"):
        doc.page_text(0)
    doc.close()  # a second close is harmless


def test_non_ascii_path(tmp_path: Path) -> None:
    pdf = one_column(tmp_path / "Müller ünïcode 文字.pdf")
    with with_pdfium(pdf) as doc:
        assert doc.page_count == 2


def test_errors_are_extracterrors_naming_the_file(tmp_path: Path) -> None:
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"this is not a pdf")
    pdfio.set_backend("pdfium")
    with pytest.raises(ExtractError, match="Cannot open PDF .*bad.pdf"):
        pdfio.open_pdf(bad)
    with pytest.raises(ExtractError, match="Cannot open PDF .*nope.pdf"):
        pdfio.open_pdf(tmp_path / "nope.pdf")
    (tmp_path / "empty.pdf").write_bytes(b"")
    with pytest.raises(ExtractError, match="Cannot open PDF"):
        extract_pdf(tmp_path / "empty.pdf")


def test_concurrent_extractions_are_serialised(tmp_path: Path) -> None:
    pdfs = [one_column(tmp_path / f"a{i}.pdf") for i in range(4)]
    pdfio.set_backend("pdfium")
    expected = extract_pdf(pdfs[0])
    results: list[object] = []
    errors: list[BaseException] = []

    def work(path: Path) -> None:
        try:
            for _ in range(5):
                results.append(extract_pdf(path))
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(p,)) for p in pdfs]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == [] and len(results) == 20
    assert all(r.candidates == expected.candidates for r in results)  # type: ignore[attr-defined]
    assert all(r.title_guesses == expected.title_guesses for r in results)  # type: ignore[attr-defined]


# --------------------------------------------------------------------------
# The synthetic set
# --------------------------------------------------------------------------


EXPECTED_TITLES = {
    "one_column": "Quantum Widgets In Disordered Magnets",
    "two_columns": "Elastic Response Of Layered Granular Media Under Shear",
    "two_columns_interleaved": "Elastic Response Of Layered Granular Media Under Shear",
    "large_title": "A Large Title Of A Thesis",
    "jstor_cover": "A Study Of Things In Places",
    "split_dois": "Splitting Identifiers Across Lines",
    "ligatures": "Efficient fluid flows in office pipes",
    "bold_title": "A Bold Title Of Moderate Length",
    "rotated": "Rotated Page Title Here",
    "empty_pages": "Late Title After Blank Pages",
    "annotated": "Annotated Paper Title Here",
}


@pytest.mark.parametrize("name", sorted(SYNTHETIC))
def test_rank_one_titles_of_the_synthetic_set(tmp_path: Path, name: str) -> None:
    """The literal rank-1 guess of each synthetic PDF (the MuPDF-based backend gave the same)."""
    pdfio.set_backend("pdfium")
    guesses = extract_pdf(SYNTHETIC[name](tmp_path / f"{name}.pdf")).title_guesses
    assert guesses[:1] == ((EXPECTED_TITLES[name],) if name in EXPECTED_TITLES else ())
