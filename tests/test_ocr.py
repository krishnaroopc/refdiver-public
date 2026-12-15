"""Tests for refdiver.ocr with a fake engine (no real OCR needed) on temp dirs.

One smoke test uses a real engine and is skipped when none is installed.
Crossref is a fake: nothing here touches the network or a real OneDrive folder.
"""

from __future__ import annotations

import argparse
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from refdiver import __main__ as cli
from refdiver import db, ocr, pdfio, pipeline, scan
from refdiver.crossref import CrossrefError
from refdiver.ocr import OcrError, OcrLine, run_ocr
from tests.pdfmaker import PageSpec, TextRun, lines_page, png_size, write_pdf, write_png_pdf

DOI = "10.1000/scanned.paper"
TITLE = "Quantum Widgets In Disordered Magnets"
META: dict[str, Any] = {
    "title": TITLE,
    "authors": [{"family": "Curie", "given": "Marie"}, {"family": "Bohr", "given": "Niels"}],
    "year": 1998,
    "journal": "Journal of Tests",
    "volume": "3",
    "issue": "1",
    "pages": "1-9",
    "doi": DOI,
    "abstract": None,
    "url": "https://doi.org/10.1000/scanned.paper",
    "type": "journal-article",
}
GOOD_LINES = [
    OcrLine("JOURNAL OF TESTS 3 (1998)", top=20, height=12),
    OcrLine("Quantum Widgets In", top=100, height=40),
    OcrLine("Disordered Magnets", top=150, height=40),
    OcrLine("M. Curie and N. Bohr", top=220, height=14),
    OcrLine(f"doi:{DOI}", top=900, height=12),
]


class FakeLookup:
    """Crossref stand-in: known DOIs, and DOIs that fail."""

    def __init__(self, known: dict[str, dict[str, Any]], failing: set[str] | None = None) -> None:
        self.known = known
        self.failing = failing if failing is not None else set()
        self.calls: list[str] = []

    def lookup_doi(self, doi: str) -> dict[str, Any] | None:
        self.calls.append(doi)
        if doi in self.failing:
            raise CrossrefError("simulated outage")
        return self.known.get(doi)


class FakeEngine:
    """Records the images it is given; returns ``lines`` or raises ``error``."""

    name = "fake"

    def __init__(self, lines: list[OcrLine] | None = None, error: Exception | None = None) -> None:
        self.lines = lines if lines is not None else GOOD_LINES
        self.error = error
        self.sizes: list[tuple[int, int]] = []

    @property
    def calls(self) -> int:
        return len(self.sizes)

    def recognize(self, image_path: Path) -> list[OcrLine]:
        self.sizes.append(png_size(image_path))  # the image must exist while OCR runs
        if self.error is not None:
            raise self.error
        return list(self.lines)


def make_pdf(path: Path, lines: list[str], pages: int = 1, size: tuple[float, float] = (595, 842)) -> Path:
    """A PDF with ``pages`` pages; ``lines`` are written on page 1 (none: no text layer)."""
    specs = [lines_page(lines) if index == 0 else PageSpec() for index in range(pages)]
    return write_pdf(path, specs, page_size=size)


@pytest.fixture
def conn():
    connection = db.open_db(":memory:")
    yield connection
    connection.close()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "OneDrive"


def ingest(conn, root: Path, lookup: FakeLookup | None = None) -> None:
    """Scan ``Papers`` and run the normal pipeline (scanned files become needs_review)."""
    pipeline.run_pipeline(conn, root, ["Papers"], lookup or FakeLookup({}))


def scanned(conn, root: Path, name: str = "scan.pdf", **kwargs: Any) -> str:
    """Add one scanned (text-less) PDF and run the pipeline; returns its rel path."""
    make_pdf(root / "Papers" / name, [], **kwargs)
    ingest(conn, root)
    return f"Papers/{name}"


def item_of(conn, rel: str) -> dict[str, Any]:
    row = db.get_file_by_path(conn, rel)
    item = db.get_item(conn, row["item_id"])
    assert item is not None
    return item


def state_of(conn, rel: str) -> ocr.OcrState | None:
    return ocr.load_state(db.get_file_by_path(conn, rel))


# --- engine detection ------------------------------------------------------


def test_detect_prefers_rapidocr_when_importable() -> None:
    status = ocr.detect_engine(
        import_module=lambda name: SimpleNamespace(RapidOCR=object),
        which=lambda name: "C:/bin/tesseract.exe",
    )
    assert status.engine is not None and status.engine.name == "rapidocr-onnxruntime"


def test_detect_tesseract_when_rapidocr_missing() -> None:
    def no_module(name: str):
        raise ImportError(name)

    status = ocr.detect_engine(
        import_module=no_module,
        which={"tesseract": "C:/bin/tesseract.exe", "ocrmypdf": "C:/bin/ocrmypdf.exe"}.get,
    )
    assert status.engine is not None and status.engine.name == "tesseract"


def test_detect_ocrmypdf_only() -> None:
    def no_module(name: str):
        raise ImportError(name)

    status = ocr.detect_engine(
        import_module=no_module, which={"ocrmypdf": "C:/bin/ocrmypdf.exe"}.get
    )
    assert status.engine is not None and status.engine.name == "ocrmypdf"


def test_detect_broken_rapidocr_install_falls_through() -> None:
    def broken(name: str):
        raise OSError("onnxruntime DLL load failed")

    status = ocr.detect_engine(import_module=broken, which=lambda name: None)
    assert status.engine is None


def test_detect_nothing_available_is_a_clear_message() -> None:
    def no_module(name: str):
        raise ImportError(name)

    status = ocr.detect_engine(import_module=no_module, which=lambda name: None)
    assert status.engine is None
    assert status.message.startswith("OCR not available")
    assert "rapidocr-onnxruntime" in status.message and "Tesseract" in status.message


# --- engines (fake module / fake subprocess) -----------------------------------


def test_group_boxes_merges_same_row_and_orders_lines() -> None:
    boxes = [
        (100.0, 140.0, 300.0, "Widgets"),
        (102.0, 141.0, 50.0, "Quantum"),
        (200.0, 214.0, 50.0, "second line"),
        (10.0, 22.0, 50.0, "  "),  # blank text is dropped
    ]
    lines = ocr.group_boxes(boxes)
    assert [ln.text for ln in lines] == ["Quantum Widgets", "second line"]
    assert lines[0].height == pytest.approx(40.0)


def test_rapidocr_engine_maps_result_to_lines(tmp_path: Path) -> None:
    class Module:
        class RapidOCR:
            def __call__(self, path: str):
                assert Path(path).name == "p.png"
                box = lambda y0, y1: [[0, y0], [90, y0], [90, y1], [0, y1]]
                return [[box(10, 30), "Hello", 0.9], [box(50, 64), "World", 0.8]], [0.1]

    lines = ocr.RapidOcrEngine(Module).recognize(tmp_path / "p.png")
    assert [(ln.text, ln.height) for ln in lines] == [("Hello", 20.0), ("World", 14.0)]


def test_rapidocr_engine_none_result_and_failure(tmp_path: Path) -> None:
    class Empty:
        class RapidOCR:
            def __call__(self, path: str):
                return None, None

    class Boom:
        class RapidOCR:
            def __call__(self, path: str):
                raise RuntimeError("model missing")

    assert ocr.RapidOcrEngine(Empty).recognize(tmp_path / "p.png") == []
    with pytest.raises(OcrError, match="model missing"):
        ocr.RapidOcrEngine(Boom).recognize(tmp_path / "p.png")


TSV = (
    "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
    "1\t1\t0\t0\t0\t0\t0\t0\t800\t1000\t-1\t\n"
    "5\t1\t1\t1\t1\t1\t50\t100\t200\t40\t95\tQuantum\n"
    "5\t1\t1\t1\t1\t2\t260\t102\t200\t38\t96\tWidgets\n"
    "5\t1\t1\t1\t2\t1\t50\t200\t100\t14\t90\tSmall\n"
    "5\t1\t1\t1\t2\t2\t160\t200\t100\t14\t-1\t \n"
)


def test_parse_tesseract_tsv_groups_words_into_lines() -> None:
    lines = ocr.parse_tesseract_tsv(TSV)
    assert [(ln.text, ln.top, ln.height) for ln in lines] == [
        ("Quantum Widgets", 100.0, 40.0),
        ("Small", 200.0, 14.0),
    ]


def test_tesseract_engine_runs_command_and_reports_failure(tmp_path: Path) -> None:
    seen: list[list[str]] = []

    def good(cmd, **kwargs):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, TSV, "")

    def bad(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, "", "no language data")

    def timeout(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, 1)

    image = tmp_path / "p.png"
    assert ocr.TesseractEngine("tess", good).recognize(image)[0].text == "Quantum Widgets"
    assert seen == [["tess", str(image), "stdout", "tsv"]]
    with pytest.raises(OcrError, match="no language data"):
        ocr.TesseractEngine("tess", bad).recognize(image)
    with pytest.raises(OcrError, match="could not run"):
        ocr.TesseractEngine("tess", timeout).recognize(image)


def test_ocrmypdf_engine_reads_sidecar(tmp_path: Path) -> None:
    def run(cmd, **kwargs):
        Path(cmd[cmd.index("--sidecar") + 1]).write_text("Line one\n\nLine two\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    lines = ocr.OcrmypdfEngine("ocrmypdf", run).recognize(tmp_path / "p.png")
    assert [ln.text for ln in lines] == ["Line one", "Line two"]
    assert ocr.guess_title(lines) is None  # no geometry, no title guess


# --- title guess and text -> extraction ------------------------------------------


def test_guess_title_takes_the_tallest_contiguous_lines() -> None:
    assert ocr.guess_title(GOOD_LINES) == "Quantum Widgets In Disordered Magnets"


def test_guess_title_edge_cases() -> None:
    assert ocr.guess_title([]) is None
    assert ocr.guess_title([OcrLine("no geometry here")]) is None
    # A short tall line (e.g. a page number or logo) is not a title.
    assert ocr.guess_title([OcrLine("7", height=90), OcrLine("A real title line", height=30)]) == (
        "A real title line"
    )


def test_extraction_from_text_finds_labeled_doi_first() -> None:
    text = "See 10.1000/other.one\nand doi:10.1000/mine.two\n"
    extraction = ocr.extraction_from_text(text)
    assert extraction.dois == ["10.1000/mine.two", "10.1000/other.one"]
    assert extraction.page_texts == (text,)


# --- page 1 only, image size -------------------------------------------------------


def test_only_page_one_is_rendered_and_image_is_capped(tmp_path: Path) -> None:
    pdf = make_pdf(tmp_path / "big.pdf", [], pages=3, size=(3000, 6000))
    engine = FakeEngine()
    ocr.ocr_first_page(pdf, engine)
    assert engine.calls == 1
    assert max(engine.sizes[0]) <= ocr.MAX_IMAGE_SIDE

    pdf = make_pdf(tmp_path / "a4.pdf", [], pages=2)
    engine = FakeEngine()
    ocr.ocr_first_page(pdf, engine)
    assert engine.calls == 1
    assert engine.sizes[0] == (pytest.approx(595 * 300 / 72, abs=2), pytest.approx(842 * 300 / 72, abs=2))


# --- run_ocr: matching and the protections --------------------------------------


def test_scanned_review_file_is_matched_and_rerun_is_a_noop(conn, root: Path) -> None:
    rel = scanned(conn, root)
    assert item_of(conn, rel)["status"] == "needs_review"
    engine, lookup = FakeEngine(), FakeLookup({DOI: META})

    result = run_ocr(conn, root, lookup, engine)

    assert result.matched == [rel]
    item = item_of(conn, rel)
    assert item["status"] == "matched" and item["doi"] == DOI and item["title"] == TITLE
    assert [a["family"] for a in item["authors"]] == ["Curie", "Bohr"]
    assert item["suggested_doi"] is None
    assert engine.calls == 1 and lookup.calls == [DOI]
    state = state_of(conn, rel)
    assert state is not None and state.outcome == ocr.OUTCOME_MATCHED and state.text is None

    again = run_ocr(conn, root, lookup, engine)
    assert engine.calls == 1 and lookup.calls == [DOI]  # nothing re-run
    assert again.processed == 0


def test_matched_items_and_files_with_text_are_not_ocrd(conn, root: Path) -> None:
    make_pdf(root / "Papers" / "text.pdf", ["Born digital", "No identifier here"])
    make_pdf(root / "Papers" / "ok.pdf", [TITLE, f"doi:{DOI}"])
    ingest(conn, root, FakeLookup({DOI: META}))
    engine = FakeEngine()

    result = run_ocr(conn, root, FakeLookup({}), engine)

    assert engine.calls == 0  # ok.pdf is matched; text.pdf is in review but has text
    assert result.has_text_layer == 1
    state = state_of(conn, "Papers/text.pdf")
    assert state is not None and state.outcome == ocr.OUTCOME_HAS_TEXT
    # Recorded: a rerun does not even open the file again.
    again = run_ocr(conn, root, FakeLookup({}), engine)
    assert again.has_text_layer == 0 and again.skipped_settled == 1


def test_b1_title_not_in_ocr_text_gives_suggestion_not_match(conn, root: Path) -> None:
    rel = scanned(conn, root)
    lines = [OcrLine("A Completely Different Heading", height=30), OcrLine(f"doi:{DOI}", height=10)]

    result = run_ocr(conn, root, FakeLookup({DOI: META}), FakeEngine(lines))

    assert result.matched == [] and result.still_review == [rel]
    item = item_of(conn, rel)
    assert item["status"] == "needs_review"
    assert item["suggested_doi"] == DOI and item["doi"] is None
    assert item["title"] == "A Completely Different Heading"  # the title guess, a hint only


def test_b1_doi_already_on_another_item_stays_in_review(conn, root: Path) -> None:
    with conn:
        db.insert_item(conn, title="Existing", doi=DOI, status="matched")
    rel = scanned(conn, root)

    result = run_ocr(conn, root, FakeLookup({DOI: META}), FakeEngine())

    assert result.matched == []
    item = item_of(conn, rel)
    assert item["status"] == "needs_review" and item["suggested_doi"] == DOI


def test_b1_supporting_information_page_stays_in_review(conn, root: Path) -> None:
    rel = scanned(conn, root)
    lines = [OcrLine("Supporting Information", height=20), *GOOD_LINES]

    result = run_ocr(conn, root, FakeLookup({DOI: META}), FakeEngine(lines))

    assert result.matched == []
    assert item_of(conn, rel)["status"] == "needs_review"
    assert item_of(conn, rel)["suggested_doi"] == DOI


def test_unknown_doi_and_no_doi_stay_in_review(conn, root: Path) -> None:
    rel = scanned(conn, root)
    lines = [OcrLine("Some Old Thesis Title", height=30), OcrLine("10.1000/nobody.knows", height=10)]

    result = run_ocr(conn, root, FakeLookup({}), FakeEngine(lines))

    assert result.still_review == [rel]
    item = item_of(conn, rel)
    assert item["status"] == "needs_review" and item["suggested_doi"] is None
    assert item["title"] == "Some Old Thesis Title"


def test_existing_title_and_suggestion_are_not_overwritten(conn, root: Path) -> None:
    rel = scanned(conn, root)
    row = db.get_file_by_path(conn, rel)
    with conn:
        db.update_item(conn, row["item_id"], title="Embedded Title", suggested_doi="10.1000/old")
    lines = [OcrLine("Different Heading Text", height=30), OcrLine(f"doi:{DOI}", height=10)]

    run_ocr(conn, root, FakeLookup({DOI: META}), FakeEngine(lines))

    item = item_of(conn, rel)
    assert item["title"] == "Embedded Title" and item["suggested_doi"] == "10.1000/old"


def test_title_blanked_by_hand_is_not_refilled_from_the_ocr_guess(conn, root: Path) -> None:
    """A title the user cleared in the panel (edited_fields) stays blank."""
    rel = scanned(conn, root)
    row = db.get_file_by_path(conn, rel)
    with conn:
        db.update_item(conn, row["item_id"], title=None)
        db.mark_edited(conn, row["item_id"], ["title"])
    lines = [OcrLine("Some Old Thesis Title", height=30), OcrLine("10.1000/nobody.knows", height=10)]

    result = run_ocr(conn, root, FakeLookup({}), FakeEngine(lines))

    assert result.still_review == [rel]
    item = item_of(conn, rel)
    assert item["title"] is None and item["edited_fields"] == ["title"]


def test_nothing_recognised_is_final(conn, root: Path) -> None:
    rel = scanned(conn, root)
    engine = FakeEngine(lines=[OcrLine("  ")])

    result = run_ocr(conn, root, FakeLookup({}), engine)

    assert result.no_text == [rel]
    assert state_of(conn, rel).outcome == ocr.OUTCOME_NO_TEXT
    run_ocr(conn, root, FakeLookup({}), engine)
    assert engine.calls == 1


def test_item_resolved_by_hand_meanwhile_is_left_alone(conn, root: Path, monkeypatch) -> None:
    rel = scanned(conn, root)
    row = db.get_file_by_path(conn, rel)
    real = ocr.ocr_first_page

    def resolve_then_ocr(path, engine):
        lines = real(path, engine)
        with conn:  # the user confirms the item in the UI while OCR runs
            db.update_item(conn, row["item_id"], status="matched", title="By hand")
        return lines

    monkeypatch.setattr(ocr, "ocr_first_page", resolve_then_ocr)
    result = run_ocr(conn, root, FakeLookup({DOI: META}), FakeEngine())

    assert result.matched == []
    assert item_of(conn, rel)["title"] == "By hand"
    assert any("not waiting for review" in msg for _, msg in result.errors)


# --- OneDrive policy ---------------------------------------------------------------


def test_cloud_only_file_is_never_opened_and_not_recorded(conn, root: Path, monkeypatch) -> None:
    rel = scanned(conn, root)
    real = scan.file_attributes
    monkeypatch.setattr(scan, "file_attributes", lambda st: real(st) | 0x400000)
    opened: list[str] = []
    monkeypatch.setattr(ocr, "extract_pdf", lambda p: opened.append(str(p)))
    monkeypatch.setattr(ocr, "ocr_first_page", lambda p, e: opened.append(str(p)))
    engine = FakeEngine()

    result = run_ocr(conn, root, FakeLookup({DOI: META}), engine)

    assert opened == [] and engine.calls == 0
    assert result.cloud_only_unprocessed == [rel]
    assert state_of(conn, rel) is None  # not recorded: a later run picks it up


def test_file_is_processed_once_it_is_local_again(conn, root: Path, monkeypatch) -> None:
    rel = scanned(conn, root)
    real = scan.file_attributes
    with monkeypatch.context() as m:
        m.setattr(scan, "file_attributes", lambda st: real(st) | 0x1000)  # OFFLINE
        assert run_ocr(conn, root, FakeLookup({DOI: META}), FakeEngine()).matched == []
    assert run_ocr(conn, root, FakeLookup({DOI: META}), FakeEngine()).matched == [rel]


def test_file_changed_since_scan_is_left_for_the_next_scan(conn, root: Path) -> None:
    rel = scanned(conn, root)
    pdf = root / "Papers" / "scan.pdf"
    make_pdf(pdf, [], pages=2)  # new size and mtime, not rescanned
    engine = FakeEngine()

    result = run_ocr(conn, root, FakeLookup({DOI: META}), engine)

    assert result.stale == [rel] and engine.calls == 0 and state_of(conn, rel) is None


def test_missing_file_is_reported_not_recorded(conn, root: Path) -> None:
    rel = scanned(conn, root)
    (root / "Papers" / "scan.pdf").unlink()

    result = run_ocr(conn, root, FakeLookup({DOI: META}), FakeEngine())

    assert [r for r, _ in result.errors] == [rel] and state_of(conn, rel) is None


def test_changed_file_gets_a_fresh_try(conn, root: Path) -> None:
    rel = scanned(conn, root)
    engine = FakeEngine(lines=[OcrLine(" ")])
    run_ocr(conn, root, FakeLookup({}), engine)  # final: no text
    assert engine.calls == 1
    make_pdf(root / "Papers" / "scan.pdf", [], pages=2)
    scan.scan_folder(conn, root, "Papers")

    result = run_ocr(conn, root, FakeLookup({DOI: META}), FakeEngine())

    assert result.matched == [rel]


def test_corrupt_pdf_is_recorded_as_unreadable(conn, root: Path) -> None:
    bad = root / "Papers" / "bad.pdf"
    bad.parent.mkdir(parents=True)
    bad.write_bytes(b"%PDF-1.4 not really")
    ingest(conn, root)
    engine = FakeEngine()

    result = run_ocr(conn, root, FakeLookup({}), engine)
    run_ocr(conn, root, FakeLookup({}), engine)

    assert engine.calls == 0 and len(result.errors) == 1
    assert state_of(conn, "Papers/bad.pdf").outcome == ocr.OUTCOME_UNREADABLE


# --- attempts, retries, limits ---------------------------------------------------------


def test_engine_failures_are_capped_then_skipped(conn, root: Path) -> None:
    rel = scanned(conn, root)
    engine = FakeEngine(error=OcrError("boom"))

    for attempt in range(1, ocr.MAX_OCR_ATTEMPTS + 1):
        result = run_ocr(conn, root, FakeLookup({}), engine)
        assert result.failed == [rel]
        assert state_of(conn, rel).attempts == attempt
    run_ocr(conn, root, FakeLookup({}), engine)

    assert engine.calls == ocr.MAX_OCR_ATTEMPTS  # the fourth run did not try
    assert item_of(conn, rel)["status"] == "needs_review"


def test_run_stops_after_repeated_engine_failures(conn, root: Path) -> None:
    for n in range(ocr.MAX_ENGINE_FAILURES_IN_A_ROW + 2):
        make_pdf(root / "Papers" / f"s{n}.pdf", [], pages=n + 1)
    ingest(conn, root)
    engine = FakeEngine(error=OcrError("boom"))

    result = run_ocr(conn, root, FakeLookup({}), engine)

    assert engine.calls == ocr.MAX_ENGINE_FAILURES_IN_A_ROW
    assert result.stopped_early is not None and "engine" in result.stopped_early


def test_crossref_failure_keeps_text_so_retry_needs_no_ocr(conn, root: Path) -> None:
    rel = scanned(conn, root)
    engine = FakeEngine()

    first = run_ocr(conn, root, FakeLookup({DOI: META}, failing={DOI}), engine)

    assert first.failed == [rel] and engine.calls == 1
    state = state_of(conn, rel)
    assert state.outcome == ocr.OUTCOME_PENDING and state.attempts == 1 and DOI in state.text
    assert item_of(conn, rel)["status"] == "needs_review"

    second = run_ocr(conn, root, FakeLookup({DOI: META}), engine)

    assert second.matched == [rel] and engine.calls == 1  # no second OCR pass
    assert item_of(conn, rel)["status"] == "matched"


def test_stored_text_retry_does_not_open_a_cloud_only_file(conn, root: Path, monkeypatch) -> None:
    rel = scanned(conn, root)
    run_ocr(conn, root, FakeLookup({DOI: META}, failing={DOI}), FakeEngine())
    real = scan.file_attributes
    monkeypatch.setattr(scan, "file_attributes", lambda st: real(st) | 0x400000)
    monkeypatch.setattr(ocr, "extract_pdf", lambda p: pytest.fail("file was opened"))

    result = run_ocr(conn, root, FakeLookup({DOI: META}), FakeEngine())

    assert result.matched == [rel]


def test_crossref_failures_are_capped_and_trip_the_breaker(conn, root: Path) -> None:
    for n in range(ocr.CROSSREF_BREAKER_THRESHOLD + 2):
        make_pdf(root / "Papers" / f"s{n}.pdf", [], pages=n + 1)
    ingest(conn, root)
    engine = FakeEngine()

    result = run_ocr(conn, root, FakeLookup({DOI: META}, failing={DOI}), engine)

    assert engine.calls == ocr.CROSSREF_BREAKER_THRESHOLD  # the rest is left for later
    assert result.stopped_early is not None and "Crossref" in result.stopped_early

    first_three = [f"Papers/s{n}.pdf" for n in range(ocr.CROSSREF_BREAKER_THRESHOLD)]
    for _ in range(ocr.MAX_OCR_ATTEMPTS - 1):  # the same three are retried (text is stored)
        run_ocr(conn, root, FakeLookup({DOI: META}, failing={DOI}), engine)
    assert [state_of(conn, rel).attempts for rel in first_three] == [ocr.MAX_OCR_ATTEMPTS] * 3

    spy = FakeLookup({DOI: META}, failing={DOI})
    run_ocr(conn, root, spy, engine)  # attempts used up: these three are not tried again
    assert [state_of(conn, rel).attempts for rel in first_three] == [ocr.MAX_OCR_ATTEMPTS] * 3
    assert engine.calls == 5  # only now the two files the breaker had deferred were OCR'd


def test_limit_counts_only_files_that_were_worked_on(conn, root: Path) -> None:
    make_pdf(root / "Papers" / "text.pdf", ["Has a text layer"])
    for n in range(3):
        make_pdf(root / "Papers" / f"s{n}.pdf", [], pages=n + 1)
    ingest(conn, root)
    engine = FakeEngine(lines=[OcrLine(" ")])

    run_ocr(conn, root, FakeLookup({}), engine, limit=2)
    assert engine.calls == 2
    run_ocr(conn, root, FakeLookup({}), engine, limit=2)
    assert engine.calls == 3  # the one left; the finished ones are skipped


def test_unexpected_error_for_one_file_does_not_stop_the_run(conn, root: Path, monkeypatch) -> None:
    for n in range(2):
        make_pdf(root / "Papers" / f"s{n}.pdf", [], pages=n + 1)
    ingest(conn, root)
    real = ocr.extract_pdf
    monkeypatch.setattr(
        ocr, "extract_pdf",
        lambda p: (_ for _ in ()).throw(RuntimeError("weird")) if Path(p).name == "s0.pdf" else real(p),
    )
    engine = FakeEngine(lines=[OcrLine(" ")])

    result = run_ocr(conn, root, FakeLookup({}), engine)

    assert [r for r, _ in result.errors] == ["Papers/s0.pdf"] and engine.calls == 1


# --- schema ------------------------------------------------------------------------


def test_old_database_gets_the_ocr_column(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    first = db.open_db(path)
    first.executescript("ALTER TABLE files DROP COLUMN ocr_json; PRAGMA user_version = 4;")
    first.close()
    second = db.open_db(path)
    try:
        assert "ocr_json" in {r[1] for r in second.execute("PRAGMA table_info(files)")}
        assert second.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    finally:
        second.close()


def test_state_for_another_size_or_garbage_is_ignored(conn, root: Path) -> None:
    rel = scanned(conn, root)
    row = db.get_file_by_path(conn, rel)
    ocr.save_state(conn, row, ocr.OcrState(outcome=ocr.OUTCOME_NO_TEXT))
    assert ocr.load_state(db.get_file_by_path(conn, rel)).outcome == ocr.OUTCOME_NO_TEXT
    with conn:
        db.update_file(conn, row["id"], size=row["size"] + 1)
    assert ocr.load_state(db.get_file_by_path(conn, rel)) is None
    with conn:
        db.update_file(conn, row["id"], size=row["size"], ocr_json="{not json")
    assert ocr.load_state(db.get_file_by_path(conn, rel)) is None


# --- command line --------------------------------------------------------------------


def test_cli_parser_knows_ocr() -> None:
    args = cli.build_parser().parse_args(["ocr", "--limit", "5", "--check"])
    assert (args.command, args.limit, args.check) == ("ocr", 5, True)


def test_cli_without_engine_says_not_available(monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        ocr, "detect_engine", lambda: ocr.EngineStatus(None, ocr.NOT_AVAILABLE_HELP)
    )
    code = cli.main(["ocr"])
    assert code == 3
    assert "OCR not available" in capsys.readouterr().err


def test_cli_check_reports_engine(monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        ocr, "detect_engine", lambda: ocr.EngineStatus(FakeEngine(), "using fake")
    )
    assert cli.main(["ocr", "--check"]) == 0
    assert "using fake" in capsys.readouterr().out


def test_cli_run_processes_the_library(tmp_path: Path, monkeypatch, capsys) -> None:
    root = tmp_path / "OneDrive"
    db_path = tmp_path / "refdiver.db"
    conn = db.open_db(db_path)
    rel = scanned(conn, root)
    conn.close()
    config = SimpleNamespace(db_path=db_path, onedrive_root=root, mailto="me@example.org")
    monkeypatch.setattr(ocr, "load_config", lambda path: config)
    monkeypatch.setattr(ocr, "detect_engine", lambda: ocr.EngineStatus(FakeEngine(), "using fake"))

    class Client(FakeLookup):
        def __init__(self, conn, mailto) -> None:
            super().__init__({DOI: META})

        def __enter__(self):
            return self

        def __exit__(self, *exc) -> None:
            return None

    monkeypatch.setattr(ocr, "CrossrefClient", Client)

    assert cli.main(["ocr", "--limit", "5"]) == 0
    out = capsys.readouterr().out
    assert f"ocr {rel}" in out and "matched:        1" in out
    check = db.open_db(db_path)
    try:
        assert item_of(check, rel)["status"] == "matched"
    finally:
        check.close()


def test_cli_rejects_bad_limit(monkeypatch, capsys) -> None:
    monkeypatch.setattr(ocr, "detect_engine", lambda: ocr.EngineStatus(FakeEngine(), "using fake"))
    assert cli.cmd_ocr(argparse.Namespace(limit=0, check=False, config=None)) == 2


# --- real engine smoke test (skipped when none is installed) ----------------------------


@pytest.mark.skipif(
    ocr.detect_engine().engine is None, reason="no OCR engine (rapidocr/tesseract/ocrmypdf) available"
)
def test_real_engine_reads_rendered_text(tmp_path: Path) -> None:
    engine = ocr.detect_engine().engine
    source = tmp_path / "source.pdf"
    write_pdf(source, [[TextRun("Quantum Widgets Magnets", 72, 120, size=28)]])
    with pdfio.open_pdf(source) as rendered:
        png = rendered.render_page(0, 200 / 72)
    width, height = png_size(png)
    pdf = write_png_pdf(tmp_path / "scan.pdf", png, width * 72 / 200, height * 72 / 200)  # image only

    lines = ocr.ocr_first_page(pdf, engine)

    text = ocr.lines_to_text(lines).lower()
    assert "quantum" in text and "magnets" in text


def test_rapidocr_engine_drops_rotated_margin_text() -> None:
    class FakeModule:
        class RapidOCR:
            def __call__(self, _path: str):
                rotated = [[10, 0], [40, 0], [40, 500], [10, 500]]
                line = [[100, 100], [400, 100], [400, 130], [100, 130]]
                return [(rotated, "Applied Physics", 0.9), (line, "Real line", 0.9)], 0.0

    lines = ocr.RapidOcrEngine(FakeModule).recognize(Path("x.png"))
    assert [ln.text for ln in lines] == ["Real line"]


def test_guess_title_ignores_low_logos_and_author_lists() -> None:
    lines = [
        OcrLine("A Real Paper Title Here", top=100, height=40),
        OcrLine("Jane Doe; John Roe", top=150, height=40),
        OcrLine("Publisher Logo Text", top=2000, height=60),
    ]
    assert ocr.guess_title(lines) == "A Real Paper Title Here"
