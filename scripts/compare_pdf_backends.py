"""Compare two PDF backends (the candidate defaults to pypdfium2, "pdfium") file by file.

Use it to compare a new PDF backend against a reference before switching to it. It
runs ``extract_pdf``, the title guesser and the OCR page render
(``ocr_first_page`` with a stub engine that only measures the image) through both
backends over a list of PDFs and writes a per-file report, so every difference can be
read before a backend is switched. Only the pdfium backend is in the repo, so a
comparison needs the other side from outside it (``--reference-module``, below).

Usage (from the repo root, with the project venv; pypdfium2 must be installed)::

    python scripts/compare_pdf_backends.py --reference-module ..\\ext_backend.py
    python scripts/compare_pdf_backends.py --reference-module ..\\ext_backend.py --paths a.pdf some\\folder
    python scripts/compare_pdf_backends.py --reference pdfium --candidate-module new_backend.py
    python scripts/compare_pdf_backends.py --reference-module E.py --db COPY.sqlite --root C:\\path\\to\\OneDrive\\root

Without ``--paths`` or ``--db`` the built-in synthetic set runs.

Where the files come from (they add up; with none given, the synthetic set runs)
    --db COPY       the ``files`` rows of a COPY of the database (never the live
                    ``refdiver.sqlite``: the script refuses that path, also its -wal
                    and -shm files). The copy is opened read-only (SQLite ``mode=ro``)
                    and never written. ``files.rel_path`` is relative to the OneDrive
                    root, and the root is NOT stored in the database (it is the
                    ``onedrive_root`` key of ``config.local.toml``), so ``--db`` needs
                    ``--root DIR`` or ``--config FILE`` (a config file, read only for its
                    ``onedrive_root``). Paths are resolved with ``db.from_rel_path``.
    --paths P...    PDF files, or folders (searched recursively for ``*.pdf``).
    --synthetic     the built-in synthetic set (written to a temp folder, deleted after).
    --limit N       stop after N files have been read (skipped files do not count).

Which files are never opened
    A file whose Windows attribute bits say cloud-only (OFFLINE, RECALL_ON_OPEN,
    RECALL_ON_DATA_ACCESS; ``scan.is_cloud_only`` / ``scan.file_attributes``, read with
    ``lstat``, which does not hydrate) is skipped and counted. A file that does not
    exist locally is skipped and counted as "missing". The DB's own ``cloud_only``
    column is not used: the live attribute bits decide. On a platform without
    ``st_file_attributes`` nothing is detected as cloud-only.

Backends
    ``--reference NAME`` is the behaviour to match (required unless ``--reference-module``
    is given); ``--candidate NAME`` (default ``pdfium``) is the one being judged. Any name
    known to ``refdiver.pdfio`` works, including a backend registered with
    ``pdfio.register_backend`` before ``main()`` is called. Exit status 2 (with a
    message) when a backend or its library is not installed.

    ``--reference-module PATH`` / ``--candidate-module PATH`` bring a backend from OUTSIDE
    the repo (for example one on a PDF library that must not be a dependency of refdiver,
    installed in a separate venv that also has the repo's code on ``PYTHONPATH``). PATH is
    a Python file that defines ``open_pdf(path: pathlib.Path) -> refdiver.pdfio.PdfDocument``
    (raising ``ExtractError`` for an unreadable or password protected file, like the
    pdfio backends) and, optionally, ``BACKEND_NAME`` (a string; default: the file name
    without ``.py``). It is loaded, registered with ``pdfio.register_backend`` under that
    name and used for that role; the name may not be ``pdfium`` or an already registered
    one, and the matching ``--reference`` / ``--candidate`` must not be given as well.
    The file is run as Python, so only pass one you wrote or read.

Output (``--out FILE``, default a ``refdiver-compare-*.jsonl`` file in the temp folder)
    JSON lines: one ``header`` line, one ``file`` line per file listed (status
    ``compared`` or ``skipped_*``; compared files carry both sides' values and a
    ``differences`` object), one ``summary`` line. The same text summary that is
    printed is written next to it as ``<out>.summary.txt``. The report holds DOIs,
    titles, authors, numbers and file labels only; page text is compared in memory and
    never stored (it appears only as similarity numbers).

What is compared per file (the difference categories, see ``CATEGORIES``)
    error                        one side raised and the other did not, or the errors
                                 differ in kind (``ExtractError`` message up to its first
                                 ": ", with the file path removed; other exceptions by
                                 type). Both failing the same way is "identical".
                                 No other category is checked when one side failed.
    doi_candidates.lost          DOIs the reference finds that the candidate does not
    doi_candidates.added         DOIs only the candidate finds
    doi_candidates.order_labeled DOIs found by both whose relative order, page or labeled
                                 flag differ
    doi_matched_position         (only with ``--db``) the DOI of a ``matched`` item is at
                                 another index of the candidate list than of the
                                 reference list
    has_text_layer, page_count, embedded_title, embedded_author
                                 as ``extract_pdf`` reports them
    title_guess_rank1            first title guess differs (exact string compare)
    title_guesses_list           the whole guess list differs (includes every rank-1 change)
    text_similarity              normalised text of pages 1-2 (NFKC, soft hyphens dropped,
                                 whitespace collapsed; word-level ``difflib`` ratio, 0..1)
                                 below ``TEXT_SIMILARITY_THRESHOLD`` on some page
    ocr_render_size              pixel size of the page-1 image ``ocr_first_page`` renders
                                 (or its error kind) differs

The extraction gate, printed in the summary as numbers and PASS / FAIL
    (a) no file loses a DOI candidate and the matched DOI keeps its position
        (a candidate error on a file the reference reads with DOIs counts as lost);
    (b) ``has_text_layer`` and ``page_count`` identical on every file (an ``error``
        difference counts as a failure);
    (c) rank-1 title guess agrees on at least 95 percent of the files read by both;
    (d) no ``matched`` item drops to ``needs_review`` in a dry re-run on the DB copy:
        NOT measured here; that is a separate dry re-run of the matching on the DB copy.
    ``--check-gate`` makes the exit status 1 when (a), (b) or (c) fails.

Everything runs offline. Exit status: 0 done, 1 gate failed (``--check-gate``), 2 usage
or environment error.
"""

from __future__ import annotations

import argparse
import difflib
import importlib.util
import json
import os
import re
import sqlite3
import struct
import sys
import tempfile
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:  # run as a script: only scripts/ is on sys.path
    sys.path.insert(0, str(REPO_ROOT))

from refdiver import config, db, pdfio  # noqa: E402
from refdiver.extract import DOI_PAGES, ExtractionResult, extract_pdf  # noqa: E402
from refdiver.ocr import OcrError, OcrLine, ocr_first_page  # noqa: E402
from refdiver.pdfio import ExtractError  # noqa: E402
from refdiver.scan import file_attributes, is_cloud_only  # noqa: E402

DEFAULT_CANDIDATE = "pdfium"

# Page text similarity (0..1) below this on any of pages 1-2 is a difference.
TEXT_SIMILARITY_THRESHOLD = 0.98
# Gate (c): share of files whose rank-1 title guess agrees.
TITLE_AGREEMENT_MIN = 0.95

CATEGORIES = (
    "error",
    "doi_candidates.lost",
    "doi_candidates.added",
    "doi_candidates.order_labeled",
    "doi_matched_position",
    "has_text_layer",
    "page_count",
    "embedded_title",
    "embedded_author",
    "title_guess_rank1",
    "title_guesses_list",
    "text_similarity",
    "ocr_render_size",
)
# Categories that make gate (b) fail.
GATE_B_CATEGORIES = ("has_text_layer", "page_count", "error")

STATUS_COMPARED = "compared"
STATUS_CLOUD_ONLY = "skipped_cloud_only"
STATUS_MISSING = "skipped_missing"
STATUS_UNREADABLE = "skipped_unreadable"
STATUS_BAD_PATH = "skipped_bad_path"
SKIP_STATUSES = (STATUS_CLOUD_ONLY, STATUS_MISSING, STATUS_UNREADABLE, STATUS_BAD_PATH)

# Library each built-in backend name needs; checked before the run starts.
_BACKEND_LIBRARIES = {"pdfium": "pypdfium2"}


class LiveDatabaseError(Exception):
    """``--db`` points at a database the harness must never open."""


class SetupError(Exception):
    """A usage or environment problem; reported and exit status 2."""


# --------------------------------------------------------------------------
# What one backend sees in one file
# --------------------------------------------------------------------------


@dataclass
class Probe:
    """Everything one backend reported for one file (page text stays in memory)."""

    error: str | None = None  # kind of the failure, None when the file was read
    error_message: str | None = None  # the message with the file path removed
    candidates: list[tuple[str, int, bool]] = field(default_factory=list)
    has_text_layer: bool = False
    page_count: int = 0
    title: str | None = None
    author: str | None = None
    title_guesses: list[str] = field(default_factory=list)
    ocr: list[int] | str | None = None  # [width, height] of the page-1 render, or "error: kind"
    page_texts: tuple[str, ...] = ()  # never written to the report

    def to_json(self) -> dict[str, Any]:
        """The report form: everything except page text."""
        if self.error is not None:
            return {"error": self.error, "error_message": self.error_message}
        return {
            "error": None,
            "candidates": [list(c) for c in self.candidates],
            "has_text_layer": self.has_text_layer,
            "page_count": self.page_count,
            "title": self.title,
            "author": self.author,
            "title_guesses": list(self.title_guesses),
            "ocr": self.ocr,
        }


def _scrub(message: str, path: Path) -> str:
    """``message`` with the file's path (as written, escaped or with forward slashes) removed."""
    text = str(path)
    for variant in (text, text.replace("\\", "\\\\"), Path(path).as_posix()):
        message = message.replace(variant, "<path>")
    return message


def error_kind(exc: BaseException, path: Path) -> str:
    """A stable name for a failure, so the two backends' errors can be compared.

    ``ExtractError`` / ``OcrError``: the message up to its first ": " with the file path
    replaced by ``<path>`` (the text after it is library detail). Other exceptions: type.
    """
    if isinstance(exc, (ExtractError, OcrError)):
        head = _scrub(str(exc), path).split(": ", 1)[0]
        return f"{type(exc).__name__}: {head}"
    return type(exc).__name__


def _png_size(png: bytes) -> list[int]:
    if png[:8] != b"\x89PNG\r\n\x1a\n" or png[12:16] != b"IHDR":
        raise OcrError("render_page did not return a PNG")
    width, height = struct.unpack(">II", png[16:24])
    return [int(width), int(height)]


class _SizeEngine:
    """An OCR engine that reads nothing and notes the size of the image it is given."""

    def __init__(self) -> None:
        self.size: list[int] | None = None

    def recognize(self, image_path: Path) -> list[OcrLine]:
        self.size = _png_size(Path(image_path).read_bytes())
        return []


def probe_file(path: Path, backend: str) -> Probe:
    """Run extraction, title guessing and the OCR render of ``path`` with ``backend``."""
    probe = Probe()
    with pdfio.use_backend(backend):
        try:
            result: ExtractionResult = extract_pdf(path)
        except Exception as exc:  # any failure is data here, not a crash of the harness
            probe.error = error_kind(exc, path)
            probe.error_message = _scrub(str(exc), path)[:300]
            return probe
        probe.candidates = [(c.doi, c.page, c.labeled) for c in result.candidates]
        probe.has_text_layer = result.has_text_layer
        probe.page_count = result.page_count
        probe.title = result.title
        probe.author = result.author
        probe.title_guesses = list(result.title_guesses)
        probe.page_texts = tuple(result.page_texts)
        engine = _SizeEngine()
        try:
            ocr_first_page(path, engine)
            probe.ocr = engine.size
        except Exception as exc:
            probe.ocr = f"error: {error_kind(exc, path)}"
    return probe


# --------------------------------------------------------------------------
# Comparison (pure functions: no files, no database)
# --------------------------------------------------------------------------


def normalise_text(text: str) -> str:
    """NFKC, soft hyphens dropped, whitespace collapsed (what page texts are compared as)."""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text.replace("\xad", ""))).strip()


def text_similarity(a: str, b: str) -> float:
    """0..1 similarity of two page texts: word-level ``difflib`` ratio after ``normalise_text``.

    Two empty texts are identical (1.0); one empty and one not is 0.0.
    """
    words_a, words_b = normalise_text(a).split(), normalise_text(b).split()
    if words_a == words_b:
        return 1.0
    if not words_a or not words_b:
        return 0.0
    return difflib.SequenceMatcher(None, words_a, words_b, autojunk=False).ratio()


def page_similarities(ref_texts: Sequence[str], cand_texts: Sequence[str]) -> list[float]:
    """Similarity of each page both sides read (pages 1-2), rounded to 4 places."""
    return [round(text_similarity(a, b), 4) for a, b in zip(ref_texts, cand_texts)]


def _doi_differences(
    ref: Probe, cand: Probe, matched_doi: str | None
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    ref_list = [list(c) for c in ref.candidates]
    cand_list = [list(c) for c in cand.candidates]
    ref_dois = [c[0] for c in ref.candidates]
    cand_dois = [c[0] for c in cand.candidates]
    lost = [d for d in ref_dois if d not in cand_dois]
    added = [d for d in cand_dois if d not in ref_dois]
    if lost:
        out["doi_candidates.lost"] = {"ref": ref_list, "cand": cand_list, "dois": lost}
    if added:
        out["doi_candidates.added"] = {"ref": ref_list, "cand": cand_list, "dois": added}
    common = [d for d in ref_dois if d in cand_dois]
    same_order = common == [d for d in cand_dois if d in common]
    ref_info = {c[0]: (c[1], c[2]) for c in ref.candidates}
    cand_info = {c[0]: (c[1], c[2]) for c in cand.candidates}
    same_info = all(ref_info[d] == cand_info[d] for d in common)
    if not (same_order and same_info):
        out["doi_candidates.order_labeled"] = {"ref": ref_list, "cand": cand_list, "dois": common}
    if matched_doi:
        key = matched_doi.lower()
        ref_index = ref_dois.index(key) if key in ref_dois else None
        cand_index = cand_dois.index(key) if key in cand_dois else None
        if ref_index is not None and ref_index != cand_index:
            out["doi_matched_position"] = {
                "ref": ref_index, "cand": cand_index, "doi": key,
            }
    return out


def compare_probes(
    ref: Probe,
    cand: Probe,
    *,
    matched_doi: str | None = None,
    threshold: float = TEXT_SIMILARITY_THRESHOLD,
) -> tuple[dict[str, dict[str, Any]], list[float]]:
    """Differences between two probes of one file: ``({category: {...}}, page similarities)``.

    Every category value has ``ref`` and ``cand`` (the reference and candidate values).
    An empty dict means identical. When one side raised, only ``error`` is reported
    (unless both raised the same kind of error, which is no difference).
    """
    if ref.error is not None or cand.error is not None:
        if ref.error == cand.error:
            return {}, []
        return {"error": {"ref": ref.error, "cand": cand.error,
                          "ref_message": ref.error_message,
                          "cand_message": cand.error_message}}, []

    diffs = _doi_differences(ref, cand, matched_doi)
    for category, a, b in (
        ("has_text_layer", ref.has_text_layer, cand.has_text_layer),
        ("page_count", ref.page_count, cand.page_count),
        ("embedded_title", ref.title, cand.title),
        ("embedded_author", ref.author, cand.author),
        ("title_guess_rank1",
         ref.title_guesses[0] if ref.title_guesses else None,
         cand.title_guesses[0] if cand.title_guesses else None),
        ("title_guesses_list", ref.title_guesses, cand.title_guesses),
        ("ocr_render_size", ref.ocr, cand.ocr),
    ):
        if a != b:
            diffs[category] = {"ref": a, "cand": b}
    similarity = page_similarities(ref.page_texts, cand.page_texts)
    if similarity and min(similarity) < threshold:
        diffs["text_similarity"] = {
            "ref": None, "cand": None, "similarity": similarity, "threshold": threshold,
        }
    return diffs, similarity


# --------------------------------------------------------------------------
# Where the files come from
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Entry:
    """One PDF to compare. ``path`` is None for a DB row whose path could not be resolved."""

    label: str  # shown in the report: rel_path for the DB, else the file name
    path: Path | None
    source: str  # "db" | "paths" | "synthetic"
    matched_doi: str | None = None  # DOI of the file's item when its status is 'matched'


def _protected_databases(extra: Iterable[Path] = ()) -> list[Path]:
    """The live database files the harness must not open: repo root, data folders, extras."""
    bases = [REPO_ROOT, config.default_data_dir()]
    try:
        bases.append(config.resolve_data_dir(None))
    except Exception:  # an odd REFDIVER_HOME must not hide the other protections
        pass
    live = [base / config.DB_NAME for base in bases]
    live.extend(Path(p) for p in extra)
    return [Path(f"{p}{suffix}") for p in live for suffix in ("", "-wal", "-shm", "-journal")]


def _same_file(a: Path, b: Path) -> bool:
    if os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b)):
        return True
    try:
        return os.path.samefile(a, b)
    except OSError:  # one of them does not exist
        return False


def refuse_live_db(db_path: Path, extra_protected: Iterable[Path] = ()) -> None:
    """Raise ``LiveDatabaseError`` if ``db_path`` is a live ``refdiver.sqlite`` (or -wal / -shm).

    The live databases are the one in the repo root, the one in the app's data folder
    (``REFDIVER_HOME``, ``%APPDATA%\\refdiver`` when frozen) and any in ``extra_protected``.
    Paths are compared after resolving links and case; a hard link to the live file is
    caught too. Nothing is opened.
    """
    for protected in _protected_databases(extra_protected):
        if _same_file(Path(db_path), protected):
            raise LiveDatabaseError(
                f"Refusing --db {db_path}: that is the live database ({protected}). "
                "Make a copy of it (e.g. with SQLite's .backup, or copy the file with the app "
                "closed) and pass the copy."
            )


def read_db_files(db_path: Path, root: Path) -> list[Entry]:
    """The ``files`` rows of a database COPY as entries under ``root``, in id order.

    The copy is opened read-only (``mode=ro`` URI, ``query_only``), never written.
    ``files.rel_path`` is resolved with ``db.from_rel_path``; a row whose path does not
    validate becomes an entry with ``path=None`` (reported, not opened). ``matched_doi``
    is the item's DOI when its status is ``matched``, else None.
    """
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        rows = conn.execute(
            "SELECT f.rel_path, i.doi, i.status FROM files f "
            "LEFT JOIN items i ON i.id = f.item_id ORDER BY f.id"
        ).fetchall()
    finally:
        conn.close()
    entries = []
    for row in rows:
        rel = row["rel_path"]
        try:
            path: Path | None = db.from_rel_path(rel, root)
        except ValueError:
            path = None
        doi = row["doi"].strip().lower() if row["status"] == "matched" and row["doi"] else None
        entries.append(Entry(rel, path, "db", doi or None))
    return entries


def entries_from_paths(paths: Iterable[Path]) -> list[Entry]:
    """Entries for PDF files and, for folders, every ``*.pdf`` below them (sorted)."""
    entries: list[Entry] = []
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            entries.extend(
                Entry(str(f.relative_to(p)), f, "paths") for f in sorted(p.rglob("*.pdf"))
            )
        else:
            entries.append(Entry(p.name, p, "paths"))
    return entries


# --- built-in synthetic set (a tiny raw PDF writer: no reportlab needed) -----

_FONTS = (b"/F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >> "
          b"/F2 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold "
          b"/Encoding /WinAnsiEncoding >>")
_PAGE_W, _PAGE_H = 595, 842


def _text(x: float, y: float, text: str, size: float = 10.0, bold: bool = False) -> bytes:
    """A text object with its baseline ``y`` points below the page top (Latin-1 text)."""
    esc = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    font = "F2" if bold else "F1"
    return f"BT /{font} {size:g} Tf 1 0 0 1 {x:.2f} {_PAGE_H - y:.2f} Tm ({esc}) Tj ET\n".encode(
        "latin-1"
    )


def _lines(lines: Sequence[str], x: float = 72.0, top: float = 100.0, step: float = 13.0,
           size: float = 10.0) -> bytes:
    return b"".join(_text(x, top + n * step, s, size) for n, s in enumerate(lines))


def _write_raw_pdf(path: Path, pages: Sequence[bytes], info: dict[str, str] | None = None) -> Path:
    """Write a PDF with Helvetica (``F1``) and Helvetica-Bold (``F2``); ``pages`` are content streams."""
    objects: list[bytes] = [b"", b""]  # catalog and page tree, filled in below
    kids = []
    for content in pages:
        objects.append(b"<< /Length %d >>\nstream\n" % len(content) + content + b"endstream")
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %d %d] /Resources << /Font << %s >> >> "
            b"/Contents %d 0 R >>" % (_PAGE_W, _PAGE_H, _FONTS, len(objects))
        )
        kids.append(b"%d 0 R" % len(objects))
    objects[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects[1] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (b" ".join(kids), len(kids))
    info_ref = b""
    if info:
        entries = b" ".join(
            b"/" + key.encode() + b" (" + value.replace("\\", "\\\\").replace("(", "\\(")
            .replace(")", "\\)").encode("latin-1") + b")" for key, value in info.items()
        )
        objects.append(b"<< " + entries + b" >>")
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
        len(objects) + 1, info_ref, xref)
    path.write_bytes(bytes(out))
    return path


_BODY = ("Body text of the paper goes on here at normal size for a while and then "
         "carries on over the line").split(" and then ")


def _body(n: int, first: str = "") -> list[str]:
    return ([first] if first else []) + [f"{_BODY[0]} line {i} {_BODY[1]}" for i in range(n)]


def write_synthetic_set(directory: Path) -> list[Path]:
    """Write the built-in synthetic PDFs into ``directory``; returns their paths.

    Small files covering what extraction cares about: a labeled and an unlabeled DOI on
    page 1 (labeled goes first), a DOI only on page 2, a DOI in the metadata, a DOI split
    over two lines, two columns written one after the other, a large (bold and plain)
    title, a cover page, a page without text, an empty file and a file that is not a PDF.
    """
    directory.mkdir(parents=True, exist_ok=True)
    big = _text(72, 90, "Rheology of entangled polymer melts under shear", 18, bold=True)
    column_a = _lines([f"Left column line {i} of the first part" for i in range(10)], x=60)
    column_b = _lines(
        [f"Right column line {i} of the second part" for i in range(9)] + ["doi:10.9999/two.columns"],
        x=320,
    )
    files = [
        _write_raw_pdf(
            directory / "labeled_and_unlabeled_doi.pdf",
            [big + _lines(_body(4, "see also 10.5555/plain.first"), top=130)
             + _lines(["doi: 10.1234/Labeled.Paper-1."], top=300)],
            {"Title": "Rheology of entangled polymer melts under shear",
             "Author": "A. Author; B. Author"},
        ),
        _write_raw_pdf(
            directory / "doi_on_page_two.pdf",
            [_lines(_body(8), top=100),
             _lines(_body(3) + ["https://doi.org/10.4321/second.page"], top=100)],
        ),
        _write_raw_pdf(
            directory / "doi_in_metadata.pdf",
            [big + _lines(_body(5), top=130)],
            {"Title": "Metadata title", "Subject": "doi:10.7777/in.the.metadata",
             "Author": "M. Etadata"},
        ),
        _write_raw_pdf(
            directory / "split_doi.pdf",
            [_lines(["Available at doi:10.1016/j.example.2020.01.-", "002 and then some text"]
                    + _body(3), top=100)],
        ),
        _write_raw_pdf(directory / "two_columns.pdf", [column_a + column_b]),
        _write_raw_pdf(
            directory / "plain_large_title.pdf",
            [_text(72, 90, "A study of title heuristics on plain large text", 20)
             + _text(72, 125, "Some Author and Another Author", 12)
             + _lines(_body(12), top=170)],
        ),
        _write_raw_pdf(
            directory / "cover_page.pdf",
            [_lines(["See discussions, stats, and author profiles for this publication at:",
                     "https://www.researchgate.net/publication/123456"], top=100),
             _text(72, 90, "The real title lives on the second page", 18, bold=True)
             + _lines(_body(10), top=140)],
        ),
        _write_raw_pdf(directory / "no_text_layer.pdf", [b"0.8 g 100 100 300 400 re f\n"]),
    ]
    (directory / "empty_file.pdf").write_bytes(b"")
    (directory / "not_a_pdf.pdf").write_bytes(b"this is not a PDF file\n" * 20)
    files += [directory / "empty_file.pdf", directory / "not_a_pdf.pdf"]
    return files


def entries_from_synthetic(directory: Path) -> list[Entry]:
    """Write the synthetic set into ``directory`` and return its entries."""
    return [Entry(p.name, p, "synthetic") for p in write_synthetic_set(directory)]


# --------------------------------------------------------------------------
# The run
# --------------------------------------------------------------------------


def path_attributes(path: Path) -> int:
    """Windows file attribute bits of ``path`` from ``lstat`` (no handle is opened)."""
    return file_attributes(os.lstat(path))


def classify_path(path: Path, attributes_of: Callable[[Path], int] = path_attributes) -> str:
    """``"local"``, ``"cloud_only"``, ``"missing"`` or ``"unreadable"`` (stat failed)."""
    try:
        attributes = attributes_of(path)
    except (FileNotFoundError, NotADirectoryError):
        return "missing"
    except OSError:
        return "unreadable"
    return "cloud_only" if is_cloud_only(attributes) else "local"


def compare_entries(
    entries: Iterable[Entry],
    reference: str,
    candidate: str = DEFAULT_CANDIDATE,
    *,
    attributes_of: Callable[[Path], int] = path_attributes,
    limit: int | None = None,
    threshold: float = TEXT_SIMILARITY_THRESHOLD,
    on_record: Callable[[dict[str, Any]], None] | None = None,
) -> list[dict[str, Any]]:
    """Compare both backends on every entry; returns one record (dict) per entry listed.

    Cloud-only, missing and unreadable files are recorded as ``skipped_*`` and never
    opened. Stops after ``limit`` files have been read. ``on_record`` is called with each
    record as it is made (progress, streaming output).
    """
    records: list[dict[str, Any]] = []
    read = 0
    for entry in entries:
        if limit is not None and read >= limit:
            break
        record: dict[str, Any] = {"type": "file", "file": entry.label, "source": entry.source}
        if entry.path is None:
            record["status"] = STATUS_BAD_PATH
        else:
            state = classify_path(entry.path, attributes_of)
            if state != "local":
                record["status"] = {
                    "cloud_only": STATUS_CLOUD_ONLY,
                    "missing": STATUS_MISSING,
                }.get(state, STATUS_UNREADABLE)
            else:
                read += 1
                ref = probe_file(entry.path, reference)
                cand = probe_file(entry.path, candidate)
                diffs, similarity = compare_probes(
                    ref, cand, matched_doi=entry.matched_doi, threshold=threshold
                )
                record.update(
                    status=STATUS_COMPARED,
                    matched_doi=entry.matched_doi,
                    ref=ref.to_json(),
                    cand=cand.to_json(),
                    similarity=similarity,
                    differences=diffs,
                )
        records.append(record)
        if on_record is not None:
            on_record(record)
    return records


# --------------------------------------------------------------------------
# Summary
# --------------------------------------------------------------------------


@dataclass
class Summary:
    """Counts and gate numbers computed from the file records."""

    reference: str
    candidate: str
    listed: int = 0
    read: int = 0
    skipped: Counter[str] = field(default_factory=Counter)
    identical: int = 0
    differing: int = 0
    by_category: Counter[str] = field(default_factory=Counter)
    matched_files: int = 0  # read files whose item is 'matched' (gate a)
    gate_a_lost: int = 0
    gate_a_moved: int = 0
    gate_b_bad: int = 0
    rank1_compared: int = 0
    rank1_equal: int = 0

    @property
    def rank1_share(self) -> float | None:
        return self.rank1_equal / self.rank1_compared if self.rank1_compared else None

    @property
    def gate_a(self) -> bool:
        return self.gate_a_lost == 0 and self.gate_a_moved == 0

    @property
    def gate_b(self) -> bool:
        return self.gate_b_bad == 0

    @property
    def gate_c(self) -> bool:
        share = self.rank1_share
        return share is not None and share >= TITLE_AGREEMENT_MIN

    def to_json(self) -> dict[str, Any]:
        return {
            "type": "summary", "reference": self.reference, "candidate": self.candidate,
            "listed": self.listed, "read": self.read, "skipped": dict(self.skipped),
            "identical": self.identical, "differing": self.differing,
            "by_category": {c: self.by_category[c] for c in CATEGORIES if self.by_category[c]},
            "gate": {
                "a_files_losing_a_doi": self.gate_a_lost,
                "a_matched_doi_moved": self.gate_a_moved,
                "a_pass": self.gate_a,
                "b_files_differing": self.gate_b_bad,
                "b_pass": self.gate_b,
                "c_rank1_equal": self.rank1_equal,
                "c_rank1_compared": self.rank1_compared,
                "c_pass": self.gate_c,
                "d": "not measured here (a separate dry re-run on the DB copy)",
            },
        }


def summarize(records: Iterable[dict[str, Any]], reference: str, candidate: str) -> Summary:
    """Count the records: read / skipped / identical / differing, per category, and the gate."""
    s = Summary(reference, candidate)
    for rec in records:
        s.listed += 1
        status = rec["status"]
        if status != STATUS_COMPARED:
            s.skipped[status] += 1
            continue
        s.read += 1
        diffs: dict[str, Any] = rec["differences"]
        if diffs:
            s.differing += 1
            s.by_category.update(diffs.keys())
        else:
            s.identical += 1
        ref, cand = rec["ref"], rec["cand"]
        if rec.get("matched_doi"):
            s.matched_files += 1
        cand_failed_alone = ref["error"] is None and cand["error"] is not None
        if "doi_candidates.lost" in diffs or (cand_failed_alone and ref["candidates"]):
            s.gate_a_lost += 1
        if "doi_matched_position" in diffs:
            s.gate_a_moved += 1
        if any(c in diffs for c in GATE_B_CATEGORIES):
            s.gate_b_bad += 1
        if ref["error"] is None and cand["error"] is None:
            s.rank1_compared += 1
            if "title_guess_rank1" not in diffs:
                s.rank1_equal += 1
    return s


def _short(value: Any, limit: int = 220) -> str:
    text = json.dumps(value, ensure_ascii=False)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def format_summary(s: Summary, records: Iterable[dict[str, Any]]) -> str:
    """The text summary: counts, gate lines, and the differing files with both values."""
    skipped_total = sum(s.skipped.values())
    lines = [
        f"PDF backend comparison: reference = {s.reference}, candidate = {s.candidate}",
        f"Files listed:                 {s.listed}",
        f"  read:                       {s.read}",
        f"  skipped, cloud-only:        {s.skipped[STATUS_CLOUD_ONLY]} (never opened)",
        f"  skipped, missing:           {s.skipped[STATUS_MISSING]}",
        f"  skipped, other:             "
        f"{skipped_total - s.skipped[STATUS_CLOUD_ONLY] - s.skipped[STATUS_MISSING]}"
        f" (unreadable {s.skipped[STATUS_UNREADABLE]}, bad path {s.skipped[STATUS_BAD_PATH]})",
        f"Identical (read, no difference): {s.identical}",
        f"Differing:                       {s.differing}",
    ]
    if s.by_category:
        lines.append("  by category:")
        lines += [f"    {c:<30} {s.by_category[c]}" for c in CATEGORIES if s.by_category[c]]
    share = s.rank1_share
    share_text = "n/a" if share is None else f"{share * 100:.1f}%"
    lines += [
        "",
        "Gate (a-c below; d is not measured by this script)",
        f"  (a) files losing a DOI candidate: {s.gate_a_lost}; matched DOI at another position: "
        f"{s.gate_a_moved} (of {s.matched_files} read files with a matched item)  "
        f"{'PASS' if s.gate_a else 'FAIL'}",
        f"  (b) files differing in has_text_layer / page_count / error: {s.gate_b_bad} of "
        f"{s.read}  {'PASS' if s.gate_b else 'FAIL'}",
        f"  (c) rank-1 title guess agrees on {s.rank1_equal} of {s.rank1_compared} "
        f"({share_text}; need >= {TITLE_AGREEMENT_MIN * 100:.0f}%)  "
        f"{'PASS' if s.gate_c else 'FAIL'}",
        "  (d) no matched item drops to needs_review: not measured here; that is the dry "
        "re-run of the matching on the DB copy, a separate step",
    ]
    differing = [r for r in records if r["status"] == STATUS_COMPARED and r["differences"]]
    if differing:
        lines += ["", f"Differing files ({len(differing)}):"]
        for rec in differing:
            lines.append(f"  {rec['file']}")
            for category in CATEGORIES:
                if category not in rec["differences"]:
                    continue
                detail = rec["differences"][category]
                if category == "text_similarity":
                    lines.append(
                        f"    {category}: similarity {detail['similarity']} "
                        f"(threshold {detail['threshold']})"
                    )
                elif category.startswith("doi_candidates"):
                    lines.append(
                        f"    {category}: {_short(detail['dois'])}  ref={_short(detail['ref'])} "
                        f"cand={_short(detail['cand'])}"
                    )
                else:
                    lines.append(
                        f"    {category}: ref={_short(detail['ref'])} cand={_short(detail['cand'])}"
                    )
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------


def _check_backend(name: str) -> None:
    """Raise ``SetupError`` with a clear message if backend ``name`` cannot be used."""
    library = _BACKEND_LIBRARIES.get(name)
    if library and importlib.util.find_spec(library) is None:
        raise SetupError(
            f"Backend {name!r} needs the Python package {library!r}, which is not installed "
            f"(pip install -r requirements.txt, or pip install {library})."
        )
    try:
        with pdfio.use_backend(name):
            pass
    except (ImportError, ValueError) as exc:
        raise SetupError(f"Backend {name!r} is not available: {exc}") from exc


def load_backend_module(path: Path) -> str:
    """Load the backend module at ``path``, register it with ``pdfio`` and return its name.

    The module defines ``open_pdf(path) -> PdfDocument`` and optionally ``BACKEND_NAME``
    (default: the file name without its suffix). ``SetupError`` for anything wrong with it.
    """
    path = Path(path)
    if not path.is_file():
        raise SetupError(f"Backend module is not a file: {path}")
    spec = importlib.util.spec_from_file_location(f"_pdf_backend_{path.stem}", path)
    if spec is None or spec.loader is None:
        raise SetupError(f"Cannot load the backend module {path} (is it a .py file?)")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as exc:  # the module's own imports (a missing library) or code failed
        raise SetupError(f"Cannot load the backend module {path}: {type(exc).__name__}: {exc}") from exc
    opener = getattr(module, "open_pdf", None)
    if not callable(opener):
        raise SetupError(f"The backend module {path} does not define open_pdf(path)")
    name = getattr(module, "BACKEND_NAME", path.stem)
    if not isinstance(name, str) or not name:
        raise SetupError(f"BACKEND_NAME in {path} must be a non-empty string")
    # Private tables on purpose: a module must not silently replace a backend that is
    # already in use (the built-in one, or another module's).
    if name in pdfio._LAZY_BACKENDS or name in pdfio._OPENERS:
        raise SetupError(f"The backend name {name!r} of {path} is already taken; set BACKEND_NAME")
    pdfio.register_backend(name, opener)
    return name


def resolve_backend(role: str, name: str | None, module: Path | None, default: str | None) -> str:
    """The backend name for ``role`` (``reference`` / ``candidate``) from the command line."""
    if module is not None:
        if name is not None:
            raise SetupError(f"Give either --{role} or --{role}-module, not both")
        return load_backend_module(module)
    chosen = name or default
    if chosen is None:
        raise SetupError(
            f"--{role} NAME or --{role}-module PATH is required: only the pdfium backend is in "
            "the repo, so the other side of a comparison must be named or loaded (see --help)."
        )
    return chosen


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="compare_pdf_backends.py",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--db", type=Path, metavar="COPY",
                        help="a COPY of refdiver.sqlite (never the live one); needs --root or --config")
    parser.add_argument("--root", type=Path, metavar="DIR",
                        help="the OneDrive root the copy's files.rel_path is relative to")
    parser.add_argument("--config", type=Path, metavar="FILE",
                        help="a config.local.toml to take onedrive_root from (read only; its "
                        "db_path is not used, --db is always explicit)")
    parser.add_argument("--paths", nargs="+", type=Path, metavar="P", default=[],
                        help="PDF files or folders (searched for *.pdf)")
    parser.add_argument("--synthetic", action="store_true",
                        help="add the built-in synthetic set (the default when no other source is given)")
    parser.add_argument("--limit", type=int, metavar="N",
                        help="stop after N files have been read")
    parser.add_argument("--out", type=Path, metavar="FILE",
                        help="JSON lines report (default: refdiver-compare-<time>.jsonl in the temp folder)")
    parser.add_argument("--reference", metavar="NAME",
                        help="reference backend: the behaviour to match (a registered name, "
                        "e.g. pdfium; required unless --reference-module is given)")
    parser.add_argument("--candidate", metavar="NAME",
                        help=f"candidate backend, the one being judged (default {DEFAULT_CANDIDATE})")
    parser.add_argument("--reference-module", type=Path, metavar="PATH",
                        help="a Python file outside the repo defining open_pdf(path) (and "
                        "optionally BACKEND_NAME): registered and used as the reference")
    parser.add_argument("--candidate-module", type=Path, metavar="PATH",
                        help="like --reference-module, for the candidate")
    parser.add_argument("--check-gate", action="store_true",
                        help="exit with status 1 when gate (a), (b) or (c) fails")
    return parser


def _resolve_root(args: argparse.Namespace) -> tuple[Path, list[Path]]:
    """The root for ``--db`` and the extra database paths to protect (from ``--config``)."""
    if args.root is not None:
        root, extra = Path(args.root), []
    elif args.config is not None:
        try:
            cfg = config.load_config(Path(args.config))
        except config.ConfigError as exc:
            raise SetupError(f"Cannot read --config: {exc}") from exc
        root, extra = Path(cfg.onedrive_root), [cfg.db_path]
    else:
        raise SetupError(
            "--db needs --root DIR (the OneDrive root) or --config FILE: the database does not "
            "store the root, its files.rel_path values are relative to it."
        )
    if not root.is_dir():
        raise SetupError(f"The root is not an existing folder: {root}")
    return root, extra


def main(argv: Sequence[str] | None = None) -> int:
    """Run the comparison; returns the exit status (0 done, 1 gate failed, 2 setup error)."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    args = build_parser().parse_args(argv)
    try:
        if args.limit is not None and args.limit < 1:
            raise SetupError("--limit must be at least 1")
        entries: list[Entry] = []
        if args.db is not None:
            refuse_live_db(args.db)  # before anything is read or opened
            root, extra = _resolve_root(args)
            refuse_live_db(args.db, extra)  # also the db_path a --config names
            if not Path(args.db).is_file():
                raise SetupError(f"--db is not a file: {args.db}")
            entries += read_db_files(args.db, root)
        elif args.root is not None or args.config is not None:
            raise SetupError("--root / --config only make sense with --db")
        entries += entries_from_paths(args.paths)
        reference = resolve_backend("reference", args.reference, args.reference_module, None)
        candidate = resolve_backend(
            "candidate", args.candidate, args.candidate_module, DEFAULT_CANDIDATE
        )
        for name in (reference, candidate):
            _check_backend(name)
    except LiveDatabaseError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (SetupError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    out = args.out or Path(tempfile.gettempdir()) / (
        f"refdiver-compare-{datetime.now():%Y%m%d-%H%M%S}.jsonl"
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    started = datetime.now().isoformat(timespec="seconds")
    use_synthetic = args.synthetic or not (args.db or args.paths)
    with tempfile.TemporaryDirectory(prefix="refdiver-synthetic-") as tmp, out.open(
        "w", encoding="utf-8"
    ) as handle:
        if use_synthetic:
            entries += entries_from_synthetic(Path(tmp))

        def write(obj: dict[str, Any]) -> None:
            handle.write(json.dumps(obj, ensure_ascii=True) + "\n")

        write({"type": "header", "reference": reference, "candidate": candidate,
               "started": started, "text_similarity_threshold": TEXT_SIMILARITY_THRESHOLD,
               "doi_pages": DOI_PAGES, "listed": len(entries)})
        records = compare_entries(
            entries, reference, candidate, limit=args.limit, on_record=write
        )
        summary = summarize(records, reference, candidate)
        write(summary.to_json())
    text = format_summary(summary, records)
    summary_path = out.with_name(out.stem + ".summary.txt")
    summary_path.write_text(text, encoding="utf-8")
    print(text, end="")
    print(f"Report:  {out}\nSummary: {summary_path}")
    if args.check_gate and not (summary.gate_a and summary.gate_b and summary.gate_c):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
