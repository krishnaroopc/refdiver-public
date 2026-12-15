"""Last-resort OCR for scanned PDFs.

Runs only on demand (``python -m refdiver ocr``), never during ``scan`` or
``watch``. It picks up files that

- have an item with status ``needs_review`` (the normal pipeline gave up),
- have no text layer on pages 1-2 (checked with ``extract_pdf``), and
- are not cloud-only.

For each one it renders **page 1 only** to an image, runs an OCR engine on it
and treats the recognised text like a text layer: DOIs are pulled out with
``extract.find_dois`` and checked through ``pipeline.decide_match``, so the
same wrong-match protections apply as for a normal file (the Crossref title
must be found in the recognised text, not a Supporting Information page, DOI
not on another item). A verified hit turns the item into ``matched``
(``review.apply_candidate``); anything else leaves it in the review queue,
with the DOI as ``suggested_doi`` if Crossref knew one. A title guess (the
largest text near the top of page 1) fills the item's title if it has none; it
is only a hint for the reviewer, nothing is looked up by title.

OneDrive policy: the file's attributes are re-read with a ``stat`` right before
the file is opened, and a cloud-only file is left alone (and not recorded, so a
later run picks it up once it is local). A file whose size or mtime differs
from the database row is also left for the next ``scan``.

State lives in ``files.ocr_json`` (size/mtime it was made for, failed-attempt
count, outcome). A file is not touched again once it has a final outcome or
after ``MAX_OCR_ATTEMPTS`` failed attempts, unless its size or mtime changes.
If OCR worked but Crossref failed, the recognised text is kept in the state, so
the retry needs only the network (no second OCR pass).

Engines, in order of preference (see ``detect_engine``): ``rapidocr-onnxruntime``
if it can be imported, the ``tesseract`` executable on PATH, the ``ocrmypdf``
executable on PATH. If none is found the result says so; nothing is installed
or downloaded by this module.
"""

from __future__ import annotations

import argparse
import csv
import importlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from refdiver import db, pdfio
from refdiver import scan as scan_module
from refdiver.config import ConfigError, load_config
from refdiver.crossref import CrossrefClient, CrossrefError
from refdiver.extract import DoiCandidate, ExtractError, ExtractionResult, extract_pdf, find_dois
from refdiver.pipeline import (
    CROSSREF_BREAKER_THRESHOLD,
    DoiLookup,
    decide_match,
)
from refdiver.review import Candidate, ReviewError, apply_candidate

# Render page 1 at this resolution, but never beyond MAX_IMAGE_SIDE pixels on
# the longer side (a poster-sized page would otherwise cost gigabytes).
OCR_DPI = 300
MAX_IMAGE_SIDE = 4000

# Failed attempts (engine error, Crossref failure) after which a file is left
# alone until it changes.
MAX_OCR_ATTEMPTS = 3
# Consecutive engine failures (over different files) after which a run stops:
# the engine itself is probably broken.
MAX_ENGINE_FAILURES_IN_A_ROW = 3

MAX_STORED_TEXT_CHARS = 30_000
SUBPROCESS_TIMEOUT = 300.0  # seconds per page for the command line engines

# Title guess: lines whose height is within this fraction of the tallest line.
TITLE_HEIGHT_FRACTION = 0.85
TITLE_MIN_CHARS = 8
TITLE_MAX_LINES = 4
TITLE_MAX_CHARS = 300

_STATE_VERSION = 1

# Outcomes after which a file is not looked at again (until it changes).
OUTCOME_MATCHED = "matched"
OUTCOME_NO_MATCH = "no_match"  # OCR ran, lookups completed, still needs review
OUTCOME_NO_TEXT = "no_text"  # OCR recognised nothing
OUTCOME_HAS_TEXT = "has_text"  # has a text layer, OCR is not for this file
OUTCOME_UNREADABLE = "unreadable"  # corrupt, encrypted or no pages
# Not final: OCR text is stored, only the lookup is left to do.
OUTCOME_PENDING = "pending"
FINAL_OUTCOMES = frozenset(
    {OUTCOME_MATCHED, OUTCOME_NO_MATCH, OUTCOME_NO_TEXT, OUTCOME_HAS_TEXT, OUTCOME_UNREADABLE}
)

NOT_AVAILABLE_HELP = (
    "OCR not available: no OCR engine found. Install rapidocr-onnxruntime "
    "(pip install rapidocr-onnxruntime) in this environment, or install "
    "Tesseract (or OCRmyPDF) and put it on PATH. refdiver does not install "
    "or download OCR engines or models by itself."
)


class OcrError(Exception):
    """The OCR engine failed on a page (message is fit to show)."""


# --------------------------------------------------------------------------
# Engines
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class OcrLine:
    """One recognised line of text. ``top`` and ``height`` are image pixels
    (``height`` 0 when the engine does not report geometry)."""

    text: str
    top: float = 0.0
    height: float = 0.0


class OcrEngine(Protocol):
    """What the pipeline needs from an engine (tests pass a fake)."""

    name: str

    def recognize(self, image_path: Path) -> list[OcrLine]:
        """Lines of text in reading order; raises OcrError on failure."""


@dataclass(frozen=True)
class EngineStatus:
    """Result of ``detect_engine``: the engine, or None with the reason."""

    engine: OcrEngine | None
    message: str


def group_boxes(boxes: Sequence[tuple[float, float, float, str]]) -> list[OcrLine]:
    """Merge ``(top, bottom, left, text)`` boxes into reading-order lines.

    Boxes whose vertical extent overlaps the current line by more than half of
    the smaller height are put on that line, left to right.
    """
    rows: list[list[tuple[float, float, float, str]]] = []
    for box in sorted(boxes, key=lambda b: (b[0], b[2])):
        if rows:
            # Compare with the line's first box, not its growing extent, so one
            # tall box cannot swallow the lines below it.
            top, bottom = rows[-1][0][0], rows[-1][0][1]
            overlap = min(bottom, box[1]) - max(top, box[0])
            if overlap > 0.5 * min(bottom - top, box[1] - box[0]):
                rows[-1].append(box)
                continue
        rows.append([box])
    lines: list[OcrLine] = []
    for row in rows:
        row.sort(key=lambda b: b[2])
        text = " ".join(b[3].strip() for b in row if b[3].strip())
        if text:
            lines.append(
                OcrLine(text, min(b[0] for b in row), max(b[1] - b[0] for b in row))
            )
    return lines


class RapidOcrEngine:
    """``rapidocr-onnxruntime`` (models ship inside the package, loaded lazily)."""

    name = "rapidocr-onnxruntime"

    def __init__(self, module: Any) -> None:
        self._module = module
        self._ocr: Any = None

    def recognize(self, image_path: Path) -> list[OcrLine]:
        try:
            if self._ocr is None:
                self._ocr = self._module.RapidOCR()
            result, _elapsed = self._ocr(str(image_path))
        except Exception as exc:  # onnxruntime/model errors are not one type
            raise OcrError(f"rapidocr failed: {type(exc).__name__}: {exc}") from exc
        boxes: list[tuple[float, float, float, str]] = []
        for entry in result or []:
            points, text = entry[0], str(entry[1])
            ys = [float(p[1]) for p in points]
            xs = [float(p[0]) for p in points]
            if len(text.strip()) >= 3 and (max(ys) - min(ys)) > 2 * (max(xs) - min(xs)):
                continue  # rotated margin text (running heads, download stamps)
            boxes.append((min(ys), max(ys), min(xs), text))
        return group_boxes(boxes)


Runner = Callable[..., "subprocess.CompletedProcess[str]"]


class TesseractEngine:
    """The ``tesseract`` command line program (TSV output gives line heights)."""

    name = "tesseract"

    def __init__(self, executable: str, runner: Runner = subprocess.run) -> None:
        self._exe = executable
        self._run = runner

    def recognize(self, image_path: Path) -> list[OcrLine]:
        try:
            proc = self._run(
                [self._exe, str(image_path), "stdout", "tsv"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=SUBPROCESS_TIMEOUT,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise OcrError(f"tesseract could not run: {exc}") from exc
        if proc.returncode != 0:
            raise OcrError(f"tesseract exited with {proc.returncode}: {proc.stderr.strip()[:200]}")
        return parse_tesseract_tsv(proc.stdout)


def parse_tesseract_tsv(tsv: str) -> list[OcrLine]:
    """Lines from ``tesseract ... tsv`` output (word rows grouped by line)."""
    groups: dict[tuple[str, str, str], list[tuple[float, float, str]]] = {}
    reader = csv.DictReader(io.StringIO(tsv), delimiter="\t", quoting=csv.QUOTE_NONE)
    for row in reader:
        text = (row.get("text") or "").strip()
        if row.get("level") != "5" or not text:
            continue
        try:
            top = float(row["top"])
            height = float(row["height"])
        except (KeyError, TypeError, ValueError):
            continue
        key = (row["block_num"], row["par_num"], row["line_num"])
        groups.setdefault(key, []).append((top, height, text))
    return [
        OcrLine(" ".join(w[2] for w in words), min(w[0] for w in words), max(w[1] for w in words))
        for words in groups.values()
    ]


class OcrmypdfEngine:
    """The ``ocrmypdf`` command line program, used for its text sidecar only.

    No geometry is available, so no title guess is made with this engine.
    """

    name = "ocrmypdf"

    def __init__(self, executable: str, runner: Runner = subprocess.run) -> None:
        self._exe = executable
        self._run = runner

    def recognize(self, image_path: Path) -> list[OcrLine]:
        sidecar = image_path.with_suffix(".txt")
        out_pdf = image_path.with_suffix(".ocr.pdf")
        try:
            proc = self._run(
                [self._exe, "--image-dpi", str(OCR_DPI), "--sidecar", str(sidecar),
                 str(image_path), str(out_pdf)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=SUBPROCESS_TIMEOUT,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise OcrError(f"ocrmypdf could not run: {exc}") from exc
        if proc.returncode != 0:
            raise OcrError(f"ocrmypdf exited with {proc.returncode}: {proc.stderr.strip()[:200]}")
        try:
            text = sidecar.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise OcrError(f"ocrmypdf wrote no text: {exc}") from exc
        return [OcrLine(line.strip()) for line in text.splitlines() if line.strip()]


def detect_engine(
    *,
    import_module: Callable[[str], Any] = importlib.import_module,
    which: Callable[[str], str | None] = shutil.which,
    runner: Runner = subprocess.run,
) -> EngineStatus:
    """The best available engine, or ``engine=None`` with a clear message.

    Only looks (an import attempt and PATH lookups); runs no OCR, loads no
    model and installs nothing. ``import_module``, ``which`` and ``runner``
    are injectable for tests.
    """
    notes: list[str] = []
    try:
        module = import_module("rapidocr_onnxruntime")
    except Exception as exc:  # ImportError, or a broken onnxruntime DLL (OSError)
        notes.append(f"rapidocr-onnxruntime not importable ({type(exc).__name__})")
    else:
        return EngineStatus(RapidOcrEngine(module), "using rapidocr-onnxruntime")
    exe = which("tesseract")
    if exe:
        return EngineStatus(TesseractEngine(exe, runner), f"using tesseract ({exe})")
    notes.append("tesseract not on PATH")
    exe = which("ocrmypdf")
    if exe:
        return EngineStatus(OcrmypdfEngine(exe, runner), f"using ocrmypdf ({exe})")
    notes.append("ocrmypdf not on PATH")
    return EngineStatus(None, f"{NOT_AVAILABLE_HELP} ({'; '.join(notes)})")


# --------------------------------------------------------------------------
# Page 1 -> text
# --------------------------------------------------------------------------


def ocr_first_page(path: str | Path, engine: OcrEngine) -> list[OcrLine]:
    """Render page 1 of ``path`` and run ``engine`` on it (no other page is read).

    Raises ExtractError if the PDF cannot be opened or has no pages, and
    OcrError if the engine fails.
    """
    path = Path(path)
    with pdfio.open_pdf(path) as doc:
        if doc.page_count < 1:
            raise ExtractError(f"PDF has no pages: {path}")
        longest_pt = max(doc.page_width(0), doc.page_height(0), 1.0)
        zoom = min(OCR_DPI / 72.0, MAX_IMAGE_SIDE / longest_pt)
        try:
            png = doc.render_page(0, zoom)
        except Exception as exc:
            raise OcrError(f"Could not render page 1: {exc}") from exc
    with tempfile.TemporaryDirectory(prefix="refdiver-ocr-") as tmp:
        image = Path(tmp) / "page1.png"
        image.write_bytes(png)
        return engine.recognize(image)


def lines_to_text(lines: Sequence[OcrLine]) -> str:
    """The recognised text, one line per line."""
    return "\n".join(line.text for line in lines if line.text.strip())


def guess_title(lines: Sequence[OcrLine]) -> str | None:
    """Best guess at the title: the first run of the tallest lines on the page.

    Needs line heights (None without them). Lines within
    ``TITLE_HEIGHT_FRACTION`` of the tallest line that has at least
    ``TITLE_MIN_CHARS`` characters, in reading order, at most
    ``TITLE_MAX_LINES`` of them. A heuristic, always for a human to check.
    """
    # Titles sit in the top half of the page; big publisher logos and footers
    # lower down must not outrank them.
    limit = 0.5 * max((ln.top for ln in lines), default=0.0)
    lines = [ln for ln in lines if ln.top <= limit] if limit > 0 else list(lines)
    tall = [ln.height for ln in lines if ln.height > 0 and len(ln.text.strip()) >= TITLE_MIN_CHARS]
    if not tall:
        return None
    cutoff = TITLE_HEIGHT_FRACTION * max(tall)
    run: list[str] = []
    for line in lines:
        is_title = (
            len(line.text.strip()) >= TITLE_MIN_CHARS
            and line.height >= cutoff
            and ";" not in line.text  # an author list, not title text
        )
        if is_title:
            run.append(line.text.strip())
            if len(run) == TITLE_MAX_LINES:
                break
        elif run:
            break
    title = " ".join(run)[:TITLE_MAX_CHARS].strip()
    return title or None


def extraction_from_text(text: str) -> ExtractionResult:
    """An ``ExtractionResult`` for recognised page-1 text (DOIs, labeled first)."""
    hits = sorted(find_dois(text), key=lambda hit: not hit[1])
    return ExtractionResult(
        title=None,
        author=None,
        candidates=[DoiCandidate(doi, 1, labeled) for doi, labeled in hits],
        has_text_layer=True,
        page_count=1,
        page_texts=(text,),
    )


# --------------------------------------------------------------------------
# State in files.ocr_json
# --------------------------------------------------------------------------


@dataclass
class OcrState:
    """What is recorded about one file's OCR (see module docstring)."""

    attempts: int = 0
    outcome: str | None = None
    engine: str | None = None
    error: str | None = None
    text: str | None = None  # recognised text, kept only while outcome is pending
    title_guess: str | None = None


def load_state(row: sqlite3.Row) -> OcrState | None:
    """The state valid for this version of the file, else None.

    None if nothing is stored, the record is unreadable or from another
    format, or it was made for a different size/mtime.
    """
    raw = row["ocr_json"]
    if not raw:
        return None
    try:
        data = json.loads(raw)
        if (
            data["v"] != _STATE_VERSION
            or data["size"] != row["size"]
            or not db.same_mtime(data["mtime_ns"], row["mtime_ns"])
        ):
            return None
        return OcrState(
            attempts=int(data["attempts"]),
            outcome=data.get("outcome"),
            engine=data.get("engine"),
            error=data.get("error"),
            text=data.get("text"),
            title_guess=data.get("title_guess"),
        )
    except (ValueError, KeyError, TypeError):
        return None


def save_state(conn: sqlite3.Connection, row: sqlite3.Row, state: OcrState) -> None:
    """Write ``state`` for the file's current size/mtime (one short transaction)."""
    data = {
        "v": _STATE_VERSION,
        "size": row["size"],
        "mtime_ns": row["mtime_ns"],
        "attempts": state.attempts,
        "outcome": state.outcome,
        "engine": state.engine,
        "error": state.error,
        "text": None if state.text is None else state.text[:MAX_STORED_TEXT_CHARS],
        "title_guess": state.title_guess,
    }
    with conn:
        db.update_file(conn, row["id"], ocr_json=json.dumps(data, ensure_ascii=False))


def _count_failed_attempt(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    state: OcrState | None,
    engine: OcrEngine,
    error: str,
) -> None:
    """Record one more failed attempt after an unexpected error (never raises)."""
    state = state or OcrState()
    state.attempts += 1
    state.error = error
    state.engine = engine.name
    try:
        save_state(conn, row, state)
    except Exception:  # the database is what failed; the error is already reported
        pass


def is_settled(state: OcrState | None) -> bool:
    """True if the file must not be tried again (final outcome or attempts used up)."""
    return state is not None and (
        state.outcome in FINAL_OUTCOMES or state.attempts >= MAX_OCR_ATTEMPTS
    )


# --------------------------------------------------------------------------
# Run
# --------------------------------------------------------------------------


@dataclass
class OcrRunResult:
    """What one run did. All paths are relative to the OneDrive root."""

    engine: str | None = None
    matched: list[str] = field(default_factory=list)
    # OCR ran and the item stays in the review queue (no DOI, or unverified).
    still_review: list[str] = field(default_factory=list)
    no_text: list[str] = field(default_factory=list)
    # Not touched: state says done, or retries used up.
    skipped_settled: int = 0
    # Left alone: cloud-only, or size/mtime differ from the database (scan first).
    cloud_only_unprocessed: list[str] = field(default_factory=list)
    stale: list[str] = field(default_factory=list)
    has_text_layer: int = 0
    # Failed this run but may be retried by a later run.
    failed: list[str] = field(default_factory=list)
    errors: list[tuple[str, str]] = field(default_factory=list)
    stopped_early: str | None = None

    @property
    def processed(self) -> int:
        """Files OCR was run on or finished from stored text."""
        return len(self.matched) + len(self.still_review) + len(self.no_text) + len(self.failed)


def review_files(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Files of ``needs_review`` items, oldest first."""
    return conn.execute(
        "SELECT f.* FROM files f JOIN items i ON i.id = f.item_id "
        "WHERE i.status = 'needs_review' ORDER BY f.id"
    ).fetchall()


def _fresh_stat(root: Path, row: sqlite3.Row) -> os.stat_result | None:
    try:
        return os.lstat(db.from_rel_path(row["rel_path"], root))
    except OSError:
        return None


def _finish_lookup(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    state: OcrState,
    lookup: DoiLookup,
    result: OcrRunResult,
) -> bool:
    """Look up the DOIs in ``state.text``; returns True if Crossref failed.

    Updates the item and the state. Returns False when the lookups completed
    (or the item was left unchanged) and True when Crossref failed.
    """
    rel = row["rel_path"]
    item_id = int(row["item_id"])
    text = state.text or ""
    extraction = extraction_from_text(text)
    try:
        decision = decide_match(conn, extraction, lookup, exclude_item_id=item_id)
    except CrossrefError as exc:
        state.attempts += 1
        state.outcome = OUTCOME_PENDING
        state.error = f"Crossref lookup failed: {exc}"
        save_state(conn, row, state)
        result.failed.append(rel)
        result.errors.append((rel, f"Crossref lookup failed (will retry): {exc}"))
        return True

    if decision.matched is not None:
        meta, doi = decision.matched
        try:
            apply_candidate(conn, item_id, Candidate("crossref", meta, meta.get("doi") or doi))
        except ReviewError as exc:  # e.g. the user resolved the item meanwhile
            result.errors.append((rel, f"Item left unchanged: {exc}"))
            return False
        state.outcome, state.text, state.error = OUTCOME_MATCHED, None, None
        save_state(conn, row, state)
        result.matched.append(rel)
        return False

    item = db.get_item(conn, item_id)
    updates: dict[str, Any] = {}
    if item is not None:
        if decision.suggestion is not None and not item["suggested_doi"]:
            meta, doi = decision.suggestion
            updates["suggested_doi"] = meta.get("doi") or doi
        # A title blanked by hand (edited_fields) stays blank.
        if state.title_guess and not item["title"] and "title" not in item["edited_fields"]:
            updates["title"] = state.title_guess
    if updates:
        with conn:
            db.update_item(conn, item_id, **updates)
    state.outcome, state.text, state.error = OUTCOME_NO_MATCH, None, None
    save_state(conn, row, state)
    result.still_review.append(rel)
    return False


SKIPPED = "skipped"  # nothing was done that counts against ``limit``
WORKED = "worked"  # OCR ran, or a stored text was looked up
ENGINE_FAILED = "engine_failed"
CROSSREF_FAILED = "crossref_failed"


def _process_row(
    conn: sqlite3.Connection,
    root: Path,
    row: sqlite3.Row,
    engine: OcrEngine,
    lookup: DoiLookup,
    result: OcrRunResult,
    state: OcrState | None,
) -> str:
    """Handle one eligible file; returns SKIPPED, WORKED, ENGINE_FAILED or CROSSREF_FAILED."""
    rel = row["rel_path"]
    state = state or OcrState()

    if state.outcome == OUTCOME_PENDING and state.text is not None:
        # An earlier run recognised the text but Crossref failed: network only,
        # the file is not opened (so cloud-only files need no special care).
        return CROSSREF_FAILED if _finish_lookup(conn, row, state, lookup, result) else WORKED

    # Attributes are re-read now: the stored flag may be stale (the user can
    # free the file's space at any time). A stat opens and hydrates nothing.
    st = _fresh_stat(root, row)
    if st is None:
        result.errors.append((rel, "File not found (will retry)"))
        return SKIPPED
    if scan_module.is_cloud_only(scan_module.file_attributes(st)):
        result.cloud_only_unprocessed.append(rel)
        return SKIPPED
    if st.st_size != row["size"] or not db.same_mtime(row["mtime_ns"], st.st_mtime_ns):
        result.stale.append(rel)
        return SKIPPED

    path = db.from_rel_path(rel, root)
    try:
        extraction = extract_pdf(path)
    except ExtractError as exc:
        return _unreadable(conn, row, result, str(exc))
    if extraction.has_text_layer:
        result.has_text_layer += 1
        save_state(conn, row, OcrState(outcome=OUTCOME_HAS_TEXT))
        return SKIPPED
    try:
        lines = ocr_first_page(path, engine)
    except ExtractError as exc:
        return _unreadable(conn, row, result, str(exc))
    except OcrError as exc:
        state.attempts += 1
        state.error = str(exc)
        state.engine = engine.name
        save_state(conn, row, state)
        result.failed.append(rel)
        result.errors.append((rel, f"{exc} (attempt {state.attempts} of {MAX_OCR_ATTEMPTS})"))
        return ENGINE_FAILED

    state.engine = engine.name
    text = lines_to_text(lines)
    if not text.strip():
        state.outcome = OUTCOME_NO_TEXT
        save_state(conn, row, state)
        result.no_text.append(rel)
        return WORKED
    state.outcome = OUTCOME_PENDING
    state.text = text
    state.title_guess = guess_title(lines)
    save_state(conn, row, state)  # a failed lookup below then needs no second OCR
    return CROSSREF_FAILED if _finish_lookup(conn, row, state, lookup, result) else WORKED


def _unreadable(
    conn: sqlite3.Connection, row: sqlite3.Row, result: OcrRunResult, message: str
) -> str:
    """Record a corrupt/encrypted PDF as final (retrying cannot help)."""
    result.errors.append((row["rel_path"], message))
    save_state(conn, row, OcrState(outcome=OUTCOME_UNREADABLE, error=message))
    return SKIPPED


def run_ocr(
    conn: sqlite3.Connection,
    root: str | Path,
    lookup: DoiLookup,
    engine: OcrEngine,
    *,
    limit: int | None = None,
    on_file: Callable[[str], None] | None = None,
) -> OcrRunResult:
    """OCR page 1 of the scanned ``needs_review`` files and look the result up.

    ``limit`` caps the number of files the engine is run on (or finished
    from stored text) in this call; files that are skipped do not count.
    The run stops early if the engine fails ``MAX_ENGINE_FAILURES_IN_A_ROW``
    times in a row or Crossref fails ``CROSSREF_BREAKER_THRESHOLD`` times in
    a row (``stopped_early`` says why; the rest is left for the next run).
    """
    result = OcrRunResult(engine=engine.name)
    root_path = Path(root)
    worked = engine_failures = crossref_failures = 0  # engine/Crossref: in a row
    for row in review_files(conn):
        if limit is not None and worked >= limit:
            break
        state = load_state(row)
        if is_settled(state):
            result.skipped_settled += 1
            continue
        if on_file is not None:
            on_file(row["rel_path"])
        try:
            outcome = _process_row(conn, root_path, row, engine, lookup, result, state)
        except Exception as exc:  # one bad file must not stop the run
            result.errors.append((row["rel_path"], f"{type(exc).__name__}: {exc}"))
            _count_failed_attempt(conn, row, state, engine, f"{type(exc).__name__}: {exc}")
            continue
        worked += outcome != SKIPPED
        engine_failures = engine_failures + 1 if outcome == ENGINE_FAILED else 0
        crossref_failures = crossref_failures + 1 if outcome == CROSSREF_FAILED else 0
        if engine_failures >= MAX_ENGINE_FAILURES_IN_A_ROW:
            result.stopped_early = f"OCR engine failed {engine_failures} times in a row"
            break
        if crossref_failures >= CROSSREF_BREAKER_THRESHOLD:
            result.stopped_early = f"Crossref failed {crossref_failures} times in a row"
            break
    return result


def format_run_summary(result: OcrRunResult) -> str:
    """Short human-readable report of a run."""
    lines = [
        f"engine:         {result.engine}",
        f"matched:        {len(result.matched)}",
        f"still needs review (OCR done): {len(result.still_review)}",
        f"no text recognised: {len(result.no_text)}",
        f"failed (will retry, up to {MAX_OCR_ATTEMPTS} attempts): {len(result.failed)}",
        f"skipped, already tried: {result.skipped_settled}",
        f"cloud-only, left unopened: {len(result.cloud_only_unprocessed)}",
        f"changed since scan, run scan first: {len(result.stale)}",
        f"has a text layer, not OCR'd: {result.has_text_layer}",
        f"errors:         {len(result.errors)}",
    ]
    if result.stopped_early:
        lines.append(f"stopped early: {result.stopped_early}")
    lines.extend(f"  cloud-only: {p}" for p in result.cloud_only_unprocessed)
    lines.extend(f"  error: {p}: {msg}" for p, msg in result.errors)
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------


def add_ocr_parser(sub: Any) -> None:
    """Register the ``ocr`` sub-command on an argparse sub-parsers object."""
    cmd = sub.add_parser(
        "ocr",
        help="last resort: OCR page 1 of scanned needs-review PDFs, then look up DOI",
    )
    cmd.add_argument(
        "--limit", type=int, default=None,
        help="OCR at most this many files in this run (default: all)",
    )
    cmd.add_argument(
        "--check", action="store_true", help="only report which OCR engine is available",
    )
    cmd.add_argument("--config", type=Path, default=None, help="path to config.local.toml")


def cmd_ocr(args: argparse.Namespace) -> int:
    """Run ``ocr``; exit code 0 ok, 1 with errors, 2 config, 3 no OCR engine."""
    status = detect_engine()
    if status.engine is None:
        print(status.message, file=sys.stderr)
        return 3
    if args.check:
        print(status.message)
        return 0
    if args.limit is not None and args.limit < 1:
        print("refdiver: --limit must be at least 1", file=sys.stderr)
        return 2
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"refdiver: {exc}", file=sys.stderr)
        return 2
    print(status.message)
    conn = db.open_db(config.db_path)
    try:
        with CrossrefClient(conn, config.mailto) as client:
            result = run_ocr(
                conn,
                config.onedrive_root,
                client,
                status.engine,
                limit=args.limit,
                on_file=lambda rel: print(f"ocr {rel}"),
            )
    finally:
        conn.close()
    print(format_run_summary(result))
    return 1 if result.errors else 0


__all__ = [
    "EngineStatus", "OcrEngine", "OcrError", "OcrLine", "OcrRunResult", "OcrState",
    "add_ocr_parser", "cmd_ocr", "detect_engine", "run_ocr",
]
