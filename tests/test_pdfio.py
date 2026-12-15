"""Tests for the PDF seam ``refdiver.pdfio``.

Three groups: the interface on real PDFs (generated with ReportLab, read by the
default pdfium backend), the errors, and a fake backend proving that
``extract_pdf``, ``guess_titles`` and ``ocr_first_page`` read PDFs through the
seam alone. The backend's own conventions are tested in ``test_pdfio_pdfium.py``.
"""

from __future__ import annotations

import ast
import struct
import sys
import zlib
from pathlib import Path

import pytest

import refdiver
from refdiver import extract, ocr, pdfio, titleguess
from refdiver.extract import extract_pdf
from refdiver.ocr import MAX_IMAGE_SIDE, OCR_DPI, OcrLine, ocr_first_page
from refdiver.pdfio import ExtractError, Line, PdfDocument
from refdiver.titleguess import guess_titles
from tests import pdfmaker

DOI = "10.1000/seam.test"
TITLE = "Quantum Widgets In Disordered Magnets"


def make_pdf(
    path: Path,
    pages: list[list[tuple[str, float, str]]],
    metadata: dict[str, str] | None = None,
    page_size: tuple[float, float] = (595, 842),
) -> Path:
    """A PDF whose pages hold ``(text, fontsize, fontname)`` lines, top to bottom.

    ``fontname`` is ``"hebo"`` for Helvetica-Bold, anything else for Helvetica.
    """
    specs = []
    for lines in pages:
        y = 80.0
        runs = []
        for text, size, font in lines:
            runs.append(pdfmaker.TextRun(text, 72, y, size=size, bold=font == "hebo"))
            y += size * 1.8
        specs.append(pdfmaker.PageSpec(runs=runs))
    return pdfmaker.write_pdf(path, specs, metadata, page_size=page_size)


def article(path: Path) -> Path:
    return make_pdf(
        path,
        [
            [
                ("Quantum Widgets In", 20, "hebo"),
                ("Disordered Magnets", 20, "hebo"),
                ("Body text of the first paragraph goes here and is long enough.", 10, "helv"),
                (f"doi:{DOI}", 10, "helv"),
            ],
            [("Second page text.", 10, "helv")],
        ],
        metadata={"title": "Embedded Title", "author": "M. Curie", "keywords": "a, b"},
    )


@pytest.fixture(autouse=True)
def default_backend():
    """Every test starts and ends on the default backend."""
    pdfio.set_backend(pdfio.DEFAULT_BACKEND)
    yield
    pdfio.set_backend(pdfio.DEFAULT_BACKEND)


# --- the interface on the default backend ----------------------------------


def test_default_backend_is_pdfium() -> None:
    assert pdfio.DEFAULT_BACKEND == "pdfium"
    assert pdfio.get_backend() == "pdfium"


def test_open_returns_a_context_manager_with_the_documented_members(tmp_path: Path) -> None:
    with pdfio.open_pdf(article(tmp_path / "a.pdf")) as doc:
        assert isinstance(doc, PdfDocument)
        assert doc.page_count == 2
        assert doc.metadata["title"] == "Embedded Title"
        assert doc.metadata["author"] == "M. Curie"
        assert doc.metadata["keywords"] == "a, b"
        assert all(isinstance(v, str) for v in doc.metadata.values())
        assert DOI in doc.page_text(0)
        assert "Second page" in doc.page_text(1)
        assert doc.page_height(0) == pytest.approx(842)
        assert doc.page_width(0) == pytest.approx(595)


def test_open_accepts_str_and_path(tmp_path: Path) -> None:
    pdf = article(tmp_path / "a.pdf")
    with pdfio.open_pdf(str(pdf)) as by_str, pdfio.open_pdf(pdf) as by_path:
        assert by_str.page_count == by_path.page_count == 2


def test_missing_metadata_values_are_empty_strings_not_none(tmp_path: Path) -> None:
    pdf = make_pdf(tmp_path / "plain.pdf", [[("Hello", 10, "helv")]])
    with pdfio.open_pdf(pdf) as doc:
        assert doc.metadata.get("title", "") == ""
        assert None not in doc.metadata.values()


def test_page_lines_have_size_bold_and_downward_geometry(tmp_path: Path) -> None:
    with pdfio.open_pdf(article(tmp_path / "a.pdf")) as doc:
        lines = doc.page_lines(0)
    assert [line.text for line in lines[:2]] == ["Quantum Widgets In", "Disordered Magnets"]
    first, second = lines[0], lines[1]
    assert isinstance(first, Line)
    assert (first.size, first.bold) == (20.0, True)
    assert lines[2].size == 10.0 and lines[2].bold is False
    assert 0 <= first.top < first.bottom < second.bottom  # y grows downward
    assert second.top > first.top


def test_page_lines_round_sizes_to_half_points(tmp_path: Path) -> None:
    pdf = make_pdf(tmp_path / "s.pdf", [[("Some line of text", 10.3, "helv")]])
    with pdfio.open_pdf(pdf) as doc:
        assert doc.page_lines(0)[0].size == 10.5


def test_page_lines_collapse_whitespace(tmp_path: Path) -> None:
    pdf = make_pdf(tmp_path / "l.pdf", [[("office   work", 12, "helv")]])
    with pdfio.open_pdf(pdf) as doc:
        texts = [line.text for line in doc.page_lines(0)]
    assert texts == ["office work"]


def test_footnote_marker_is_left_out_of_text_and_size(tmp_path: Path) -> None:
    width = pdfmaker.text_width("A Title With A Footnote", 20, bold=True)
    pdf = pdfmaker.write_pdf(tmp_path / "fn.pdf", [[
        pdfmaker.TextRun("A Title With A Footnote", 72, 100, size=20, bold=True),
        pdfmaker.TextRun("1", 72 + width, 94, size=10, bold=True),
    ]])
    with pdfio.open_pdf(pdf) as opened:
        lines = opened.page_lines(0)
    assert [(line.text, line.size) for line in lines] == [("A Title With A Footnote", 20.0)]


def test_clean_line() -> None:
    assert pdfio.clean_line("  a­ b\t\tc ﬁx ") == "a b c fix"


def test_out_of_range_page_raises_indexerror(tmp_path: Path) -> None:
    with pdfio.open_pdf(article(tmp_path / "a.pdf")) as doc:
        for method in (doc.page_text, doc.page_lines, doc.page_height, doc.page_width):
            with pytest.raises(IndexError):
                method(2)
            with pytest.raises(IndexError):
                method(-1)
        with pytest.raises(IndexError):
            doc.render_page(2, 1.0)


def test_render_page_is_a_png_of_the_documented_size(tmp_path: Path) -> None:
    pdf = article(tmp_path / "a.pdf")
    with pdfio.open_pdf(pdf) as doc:
        png = doc.render_page(0, 2.0)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = struct.unpack(">II", png[16:24])
    assert (width, height) == (1190, 1684)
    assert pdfmaker.png_size(png) == (1190, 1684)
    with pdfio.open_pdf(pdf) as doc:  # a fractional size rounds up (ceil(x - 0.001))
        assert pdfmaker.png_size(doc.render_page(0, 300 / 72)) == (2480, 3509)


def test_close_via_with_block_and_explicit_close(tmp_path: Path) -> None:
    pdf = article(tmp_path / "a.pdf")
    doc = pdfio.open_pdf(pdf)
    doc.close()
    with pytest.raises(Exception):  # noqa: B017 - the library's own "document closed" error
        doc.page_text(0)
    with pdfio.open_pdf(pdf) as inside:
        pass
    with pytest.raises(Exception):  # noqa: B017
        inside.page_text(0)


# --- errors ----------------------------------------------------------------


def test_not_a_pdf_raises_extracterror_naming_the_file(tmp_path: Path) -> None:
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"this is not a pdf")
    with pytest.raises(ExtractError, match="Cannot open PDF .*bad.pdf"):
        pdfio.open_pdf(bad)


def test_missing_file_raises_extracterror(tmp_path: Path) -> None:
    with pytest.raises(ExtractError, match="Cannot open PDF"):
        pdfio.open_pdf(tmp_path / "nope.pdf")


def test_password_protected_raises_extracterror(tmp_path: Path) -> None:
    enc = pdfmaker.write_pdf(tmp_path / "enc.pdf", [["secret"]], password="u")
    with pytest.raises(ExtractError, match="password protected: .*enc.pdf"):
        pdfio.open_pdf(enc)


def test_extracterror_is_the_same_class_everywhere() -> None:
    assert extract.ExtractError is pdfio.ExtractError
    assert ocr.ExtractError is pdfio.ExtractError


# --- backend selection -----------------------------------------------------


def test_unknown_backend_is_a_valueerror_and_leaves_the_selection_alone() -> None:
    with pytest.raises(ValueError, match="Unknown PDF backend 'nope'"):
        pdfio.set_backend("nope")
    assert pdfio.get_backend() == pdfio.DEFAULT_BACKEND


def test_use_backend_restores_the_previous_choice_even_on_error() -> None:
    pdfio.register_backend("fake-select", lambda path: FakeDocument([]))
    with pytest.raises(RuntimeError):
        with pdfio.use_backend("fake-select"):
            assert pdfio.get_backend() == "fake-select"
            raise RuntimeError("boom")
    assert pdfio.get_backend() == pdfio.DEFAULT_BACKEND


def test_register_backend_replaces_an_existing_name(tmp_path: Path) -> None:
    pdfio.register_backend("fake-replace", lambda path: FakeDocument([], page_count=1))
    pdfio.register_backend("fake-replace", lambda path: FakeDocument([], page_count=7))
    with pdfio.use_backend("fake-replace"), pdfio.open_pdf(tmp_path / "x.pdf") as doc:
        assert doc.page_count == 7


# --- a fake backend: the three modules use the seam alone -------------------


def png_bytes(width: int, height: int) -> bytes:
    """A real, minimal PNG of the given size (white, 8-bit RGB), written with ``zlib``."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    rows = (b"\x00" + b"\xff" * (3 * width)) * height
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


class FakeDocument(PdfDocument):
    """A PDF made of plain Python data; records how it was used."""

    def __init__(
        self,
        pages: list[tuple[str, list[Line]]],
        meta: dict[str, str] | None = None,
        page_count: int | None = None,
        size: tuple[float, float] = (600.0, 800.0),
    ) -> None:
        self._pages = pages
        self._meta = meta or {}
        self._count = len(pages) if page_count is None else page_count
        self._size = size
        self.closed = False
        self.rendered: list[tuple[int, float]] = []

    @property
    def metadata(self) -> dict[str, str]:
        return self._meta

    @property
    def page_count(self) -> int:
        return self._count

    def page_text(self, index: int) -> str:
        return self._pages[index][0]

    def page_lines(self, index: int) -> list[Line]:
        return self._pages[index][1]

    def page_height(self, index: int) -> float:
        return self._size[1]

    def page_width(self, index: int) -> float:
        return self._size[0]

    def render_page(self, index: int, zoom: float) -> bytes:
        self.rendered.append((index, zoom))
        return png_bytes(round(self._size[0] * zoom), round(self._size[1] * zoom))

    def close(self) -> None:
        self.closed = True


def fake_article() -> FakeDocument:
    lines = [
        Line("Quantum Widgets In", 20.0, True, 80.0, 100.0),
        Line("Disordered Magnets", 20.0, True, 104.0, 124.0),
        Line("Body text of the first paragraph goes here and is long enough.", 10.0, False,
             200.0, 212.0),
        Line("M. Curie and N. Bohr", 10.0, False, 150.0, 162.0),
    ]
    text = "\n".join(line.text for line in lines) + f"\ndoi:{DOI}\n"
    return FakeDocument(
        [(text, lines), ("Second page", [])],
        meta={"title": "Embedded Title", "keywords": "10.1000/in.keywords"},
    )


@pytest.fixture
def no_pdf_library_outside_the_seam(monkeypatch: pytest.MonkeyPatch) -> None:
    """Any fresh ``import pypdfium2`` from now on raises ImportError."""
    monkeypatch.setitem(sys.modules, "pypdfium2", None)
    monkeypatch.setitem(sys.modules, "pypdfium2.raw", None)


def use_fake(doc: FakeDocument) -> list[Path]:
    opened: list[Path] = []

    def opener(path: Path) -> PdfDocument:
        opened.append(path)
        return doc

    pdfio.register_backend("fake", opener)
    pdfio.set_backend("fake")
    return opened


def test_extract_pdf_works_from_the_interface_alone(
    monkeypatch: pytest.MonkeyPatch, no_pdf_library_outside_the_seam: None
) -> None:
    doc = fake_article()
    opened = use_fake(doc)
    result = extract_pdf("anything.pdf")
    assert opened == [Path("anything.pdf")]
    assert [(c.doi, c.page) for c in result.candidates] == [
        ("10.1000/in.keywords", 0),
        (DOI, 1),
    ]
    assert result.has_text_layer is True
    assert result.page_count == 2
    assert result.title_guesses[0] == "Quantum Widgets In Disordered Magnets"
    assert doc.closed is True


def test_extract_pdf_propagates_the_seams_errors(
    monkeypatch: pytest.MonkeyPatch, no_pdf_library_outside_the_seam: None
) -> None:
    def refuse(path: Path) -> PdfDocument:
        raise ExtractError(f"PDF is password protected: {path}")

    pdfio.register_backend("fake-refuse", refuse)
    pdfio.set_backend("fake-refuse")
    with pytest.raises(ExtractError, match="password"):
        extract_pdf("locked.pdf")


def test_guess_titles_works_from_the_interface_alone(
    no_pdf_library_outside_the_seam: None,
) -> None:
    doc = fake_article()
    assert guess_titles(doc, "Embedded Title") == (
        "Quantum Widgets In Disordered Magnets",
        "Embedded Title",
    )


def test_guess_titles_uses_the_lines_it_is_given_not_the_text(
    no_pdf_library_outside_the_seam: None,
) -> None:
    """A page with no text layer lines and little text gives no layout guess."""
    doc = FakeDocument([("", [])])
    assert guess_titles(doc) == ()


def test_ocr_first_page_renders_through_the_seam_and_hands_the_engine_a_png(
    monkeypatch: pytest.MonkeyPatch, no_pdf_library_outside_the_seam: None
) -> None:
    doc = FakeDocument([("", [])], size=(612.0, 792.0))
    use_fake(doc)
    seen: dict[str, object] = {}

    class Engine:
        name = "fake"

        def recognize(self, image_path: Path) -> list[OcrLine]:
            seen["bytes"] = image_path.read_bytes()
            seen["suffix"] = image_path.suffix
            return [OcrLine("hello")]

    lines = ocr_first_page("scan.pdf", Engine())
    assert lines == [OcrLine("hello")]
    assert doc.closed is True
    assert doc.rendered == [(0, min(OCR_DPI / 72.0, MAX_IMAGE_SIDE / 792.0))]
    assert seen["suffix"] == ".png"
    png = seen["bytes"]
    assert isinstance(png, bytes) and png[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = struct.unpack(">II", png[16:24])
    zoom = doc.rendered[0][1]
    assert (width, height) == (round(612 * zoom), round(792 * zoom))


def test_ocr_first_page_caps_the_image_side(
    monkeypatch: pytest.MonkeyPatch, no_pdf_library_outside_the_seam: None
) -> None:
    doc = FakeDocument([("", [])], size=(100.0, 10000.0))
    use_fake(doc)

    class Engine:
        name = "fake"

        def recognize(self, image_path: Path) -> list[OcrLine]:
            return []

    ocr_first_page("tall.pdf", Engine())
    assert doc.rendered[0][1] == pytest.approx(MAX_IMAGE_SIDE / 10000.0)


def test_ocr_first_page_with_no_pages_is_an_extracterror(
    monkeypatch: pytest.MonkeyPatch, no_pdf_library_outside_the_seam: None
) -> None:
    doc = FakeDocument([])
    use_fake(doc)
    with pytest.raises(ExtractError, match="no pages"):
        ocr_first_page("empty.pdf", object())  # type: ignore[arg-type]
    assert doc.closed is True


def test_ocr_render_failure_is_an_ocrerror(
    monkeypatch: pytest.MonkeyPatch, no_pdf_library_outside_the_seam: None
) -> None:
    class Broken(FakeDocument):
        def render_page(self, index: int, zoom: float) -> bytes:
            raise RuntimeError("no renderer")

    use_fake(Broken([("", [])]))
    with pytest.raises(ocr.OcrError, match="Could not render page 1: no renderer"):
        ocr_first_page("x.pdf", object())  # type: ignore[arg-type]


# --- nothing but pdfio touches the PDF library -----------------------------


def imported_roots(source: str) -> set[str]:
    roots: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            roots.add(node.module.split(".")[0])
    return roots


def test_only_pdfio_imports_a_pdf_library() -> None:
    package = Path(refdiver.__file__).parent
    offenders = [
        path.name
        for path in sorted(package.rglob("*.py"))
        if path.name != "pdfio.py"
        and not path.name.startswith("pdfio_")
        and imported_roots(path.read_text(encoding="utf-8")) & {"pypdfium2"}
    ]
    assert offenders == []


def test_the_three_modules_do_not_even_have_the_library_as_a_name() -> None:
    for module in (extract, titleguess, ocr):
        assert not hasattr(module, "pypdfium2")


def test_pdfio_imports_its_backend_lazily() -> None:
    """Importing the seam must not import the library (only opening a PDF does)."""
    tree = ast.parse(Path(pdfio.__file__).read_text(encoding="utf-8"))
    top_level = {
        alias.name.split(".")[0]
        for node in tree.body
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert "pypdfium2" not in top_level
    assert "refdiver" not in top_level


def test_the_default_backend_is_built_in_and_named_in_the_pyinstaller_spec() -> None:
    """The backend module is found by a string, so PyInstaller needs it as a hidden import."""
    assert pdfio.DEFAULT_BACKEND in pdfio._LAZY_BACKENDS
    spec = (Path(refdiver.__file__).parent.parent / "refdiver-desktop.spec").read_text(
        encoding="utf-8"
    )
    for module in pdfio._LAZY_BACKENDS.values():
        assert f'"{module}"' in spec
    assert "pypdfium2" in spec
