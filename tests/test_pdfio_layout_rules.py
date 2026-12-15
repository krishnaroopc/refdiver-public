"""More pins for the pdfium backend's line and block rules, and for encrypted files.

Each test here pins one rule of ``refdiver.pdfio_pdfium`` that the other tests
did not exercise (found by mutation testing: changing the rule left every
other test passing):

* rotated text: the writing direction and the y axis of the character origins
  decide which steps are "along" the line (spaces) and which are "across" it;
* a line more than ``PARAGRAPH_DIST`` above the previous one starts a new block,
  and blocks are sorted top to bottom in ``page_lines``;
* an indented line in a new text object starts a new block;
* a change of writing direction starts a new block;
* bold needs MORE than half of the line's characters in a bold font;
* a file with only an owner password (no user password) opens and reads.

PDFs are written by hand with the helpers of ``tests/test_pdfio_pdfium.py``
(base-14 fonts, exact content streams), except the encrypted one (ReportLab).
"""

from __future__ import annotations

import math
from pathlib import Path

import pytest

pytest.importorskip(
    "pypdfium2",
    reason="pypdfium2 is not installed (pip install -r requirements.txt); "
    "the pdfium backend tests need it",
)

from refdiver.extract import extract_pdf  # noqa: E402
from refdiver.ocr import ocr_first_page  # noqa: E402
from refdiver.pdfio import ExtractError  # noqa: E402
from tests.test_pdfio_pdfium import A4, t, width, with_pdfium, write_pdf  # noqa: E402

# Helvetica-Bold advance widths (1/1000 em) of the letters used below.
HELVETICA_BOLD = {"a": 556, "b": 611, "c": 556}


def _rotated_words(words: list[str], degrees: float, x: float = 150.0, y: float = 400.0,
                   size: float = 10.0, gap_em: float = 0.25) -> bytes:
    """Words in separate text objects along a baseline rotated ``degrees`` counterclockwise.

    The words are separated by a gap of ``gap_em`` (no space characters), so the
    backend has to make the spaces from the geometry. ``y`` is measured down from
    the top of the page.
    """
    c, s = math.cos(math.radians(degrees)), math.sin(math.radians(degrees))
    pdf_x, pdf_y = x, A4[1] - y
    out = b""
    for word in words:
        out += (
            f"BT /F1 {size:g} Tf {c:.6f} {s:.6f} {-s:.6f} {c:.6f} {pdf_x:.3f} {pdf_y:.3f} Tm "
            f"({word}) Tj ET\n"
        ).encode("latin-1")
        step = width(word, size) + gap_em * size
        pdf_x, pdf_y = pdf_x + step * c, pdf_y + step * s
    return out


@pytest.mark.parametrize("degrees", [30.0, 90.0])
def test_rotated_text_keeps_its_words_on_one_line(tmp_path: Path, degrees: float) -> None:
    words = ["abc", "def", "fade"]
    path = write_pdf(tmp_path / "rot.pdf", [_rotated_words(words, degrees)])
    with with_pdfium(path) as doc:
        assert doc.page_text(0) == "abc def fade\n"
        lines = doc.page_lines(0)
    assert [line.text for line in lines] == ["abc def fade"]


def test_a_line_far_above_the_previous_one_is_a_new_block_sorted_first(tmp_path: Path) -> None:
    # Content order: the lower line first, then one 5 em higher (more than
    # PARAGRAPH_DIST): two blocks, which page_lines sorts top to bottom.
    content = t(72, 300, "bed cafe") + t(72, 250, "dab face")
    with with_pdfium(write_pdf(tmp_path / "p.pdf", [content])) as doc:
        assert doc.page_text(0) == "bed cafe\ndab face\n"  # content order
        assert [line.text for line in doc.page_lines(0)] == ["dab face", "bed cafe"]


def test_an_indented_line_in_a_new_text_object_is_a_new_block(tmp_path: Path) -> None:
    # The second line sits 1.2 em higher (a new line, not a new paragraph) but is
    # indented and in its own text object: a new block, sorted above the first.
    content = t(72, 212, "bed cafe") + t(150, 200, "dab face")
    with with_pdfium(write_pdf(tmp_path / "i.pdf", [content])) as doc:
        assert [line.text for line in doc.page_lines(0)] == ["dab face", "bed cafe"]


def test_blocks_are_sorted_by_their_bottom_edge_not_their_top(tmp_path: Path) -> None:
    # Block A: three lines (top about 101, bottom about 136). Block B: one indented
    # line in its own text object, inside A's height (top about 111, bottom about
    # 122). Sorted by bottom edge (MuPDF's sorted extraction) B comes first; by top
    # edge it would come after A.
    block_a = t(72, 110, "abc") + t(72, 122, "bad") + t(72, 134, "cab")
    block_b = t(300, 120, "fed")
    with with_pdfium(write_pdf(tmp_path / "s.pdf", [block_a + block_b])) as doc:
        assert [line.text for line in doc.page_lines(0)] == ["fed", "abc", "bad", "cab"]


def test_a_change_of_writing_direction_starts_a_new_block(tmp_path: Path) -> None:
    # "abc" horizontally, then "def" going up the page, starting just after it.
    horizontal = t(72, 300, "abc")
    vertical = _rotated_words(["def"], 90.0, x=72 + width("abc") + 2.0, y=300.0)
    with with_pdfium(write_pdf(tmp_path / "d.pdf", [horizontal + vertical])) as doc:
        assert sorted(line.text for line in doc.page_lines(0)) == ["abc", "def"]


def test_a_clip_around_a_form_applies_to_the_text_inside_it(tmp_path: Path) -> None:
    # The clip is set on the page, around the form's Do; the form's own content
    # has no clip. Its upper line lies entirely outside the page's clip.
    page = b"q 0 0 595 300 re W n /Fm1 Do Q\n"
    form = t(72, A4[1] - 100, "kept low") + t(72, A4[1] - 600, "dropped high")
    with with_pdfium(write_pdf(tmp_path / "fc.pdf", [page], form=form)) as doc:
        assert doc.page_text(0) == "kept low\n"


def test_every_trailing_footnote_span_is_left_out(tmp_path: Path) -> None:
    # A title followed by two small marker spans in different fonts ("1" then "*"):
    # both are dropped from the text and the size, not just the last one.
    title_end = 72 + width("abcdef", 14)
    content = (t(72, 200, "abcdef", 14) + t(title_end, 200, "1", 7)
               + t(title_end + 0.556 * 7, 200, "*", 7, font="F3"))
    with with_pdfium(write_pdf(tmp_path / "fn.pdf", [content])) as doc:
        (line,) = doc.page_lines(0)
    assert (line.text, line.size) == ("abcdef", 14.0)


def test_a_line_exactly_half_bold_is_not_bold(tmp_path: Path) -> None:
    bold_width = sum(HELVETICA_BOLD[ch] for ch in "abc") * 10 / 1000
    half = t(72, 200, "abc", font="F2") + t(72 + bold_width, 200, "def", font="F1")
    more = t(72, 300, "abc", font="F2") + t(72 + bold_width, 300, "de", font="F1")
    with with_pdfium(write_pdf(tmp_path / "b.pdf", [half + more])) as doc:
        lines = {line.text: line.bold for line in doc.page_lines(0)}
    assert lines == {"abcdef": False, "abcde": True}


def test_an_owner_password_only_pdf_opens_and_reads(tmp_path: Path) -> None:
    from reportlab.lib.pdfencrypt import StandardEncryption
    from reportlab.pdfgen.canvas import Canvas

    path = tmp_path / "owner.pdf"
    # Empty user password, an owner password, copying and printing not permitted:
    # readers open it without a password (MuPDF did), so refdiver must read it.
    encrypt = StandardEncryption("", "owner-secret", canPrint=0, canCopy=0, canModify=0,
                                 strength=128)
    canvas = Canvas(str(path), pagesize=A4, encrypt=encrypt, invariant=True)
    canvas.setFont("Helvetica", 12)
    canvas.drawString(72, A4[1] - 72, "doi:10.1000/owner.only")
    canvas.showPage()
    canvas.save()
    assert b"/Encrypt" in path.read_bytes()

    result = extract_pdf(path)
    assert result.dois == ["10.1000/owner.only"]
    assert result.has_text_layer and result.page_count == 1

    class SizeEngine:
        size: tuple[int, int] | None = None

        def recognize(self, image_path: Path) -> list:
            self.size = (1, 1) if Path(image_path).read_bytes()[:4] == b"\x89PNG" else None
            return []

    engine = SizeEngine()
    ocr_first_page(path, engine)
    assert engine.size == (1, 1)

    # The same file with a user password still needs it.
    locked = tmp_path / "user.pdf"
    canvas = Canvas(str(locked), pagesize=A4, invariant=True,
                    encrypt=StandardEncryption("user-secret", "owner-secret", strength=128))
    canvas.drawString(72, 700, "doi:10.1000/locked")
    canvas.showPage()
    canvas.save()
    with pytest.raises(ExtractError, match="password protected"):
        extract_pdf(locked)
