"""Tests for ``scripts/compare_pdf_backends.py``, on synthetic PDFs and a temp DB.

Nothing here touches the real database, config or library. The "broken backend" is a test
double registered with ``pdfio.register_backend``: it wraps the pdfium backend and breaks
one thing at a time, and the reference side of every comparison is the pdfium backend
itself (the only real backend in the repo). Tests that need pypdfium2 or reportlab skip
with a stated reason when the package is missing.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from refdiver import db, pdfio
from refdiver.pdfio import ExtractError, Line, PdfDocument

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "compare_pdf_backends.py"
_spec = importlib.util.spec_from_file_location("compare_pdf_backends", SCRIPT)
assert _spec and _spec.loader
cmp = importlib.util.module_from_spec(_spec)
sys.modules["compare_pdf_backends"] = cmp
_spec.loader.exec_module(cmp)

REPO_ROOT = SCRIPT.parents[1]
DOUBLE = "test-double"
LABELED = "labeled_and_unlabeled_doi.pdf"
LABELED_DOI = "10.1234/labeled.paper-1"


@pytest.fixture(autouse=True)
def default_backend():
    """Every test starts and ends on the default backend."""
    pdfio.set_backend(pdfio.DEFAULT_BACKEND)
    yield
    pdfio.set_backend(pdfio.DEFAULT_BACKEND)


# --------------------------------------------------------------------------
# A test-double backend: the pdfium backend with one thing broken
# --------------------------------------------------------------------------


@dataclass
class Tweaks:
    """What the double breaks (everything off: a faithful copy of the pdfium backend)."""

    drop_dois: bool = False  # "10." -> "10 " in page text: no DOI is found
    unlabel: bool = False  # "doi:" labels removed from page text
    extra_doi: str | None = None  # a DOI added to page 1 ...
    extra_first: bool = False  # ... before the text (else after it)
    no_text: bool = False
    page_count_delta: int = 0
    title: str | None = None
    author: str | None = None
    retitle: bool = False  # every line gets a prefix: other title guesses
    reverse_lines: bool = False  # page text lines in reverse order
    render_scale: float = 1.0
    fail_on: str | None = None  # file name that raises ``fail_with``
    fail_with: str = "Cannot open PDF <path>: boom"


class DoubleDocument(PdfDocument):
    def __init__(self, inner: PdfDocument, tweaks: Tweaks) -> None:
        self._inner = inner
        self._t = tweaks

    @property
    def metadata(self) -> dict[str, str]:
        meta = dict(self._inner.metadata)
        if self._t.title is not None:
            meta["title"] = self._t.title
        if self._t.author is not None:
            meta["author"] = self._t.author
        return meta

    @property
    def page_count(self) -> int:
        return self._inner.page_count + self._t.page_count_delta

    def page_text(self, index: int) -> str:
        t = self._t
        if t.no_text:
            return ""
        if index >= self._inner.page_count:
            return ""
        text = self._inner.page_text(index)
        if t.drop_dois:
            text = text.replace("10.", "10 ")
        if t.unlabel:
            text = text.replace("doi:", "").replace("doi: ", "")
        if t.extra_doi and index == 0:
            text = f"doi:{t.extra_doi}\n{text}" if t.extra_first else f"{text}\ndoi:{t.extra_doi}\n"
        if t.reverse_lines:
            text = "\n".join(reversed(text.splitlines()))
        return text

    def page_lines(self, index: int) -> list[Line]:
        lines = self._inner.page_lines(index)
        if self._t.retitle:
            lines = [Line("Zz " + ln.text, ln.size, ln.bold, ln.top, ln.bottom) for ln in lines]
        return lines

    def page_height(self, index: int) -> float:
        return self._inner.page_height(index)

    def page_width(self, index: int) -> float:
        return self._inner.page_width(index)

    def render_page(self, index: int, zoom: float) -> bytes:
        return self._inner.render_page(index, zoom * self._t.render_scale)

    def close(self) -> None:
        self._inner.close()


def register_double(tweaks: Tweaks | None = None, opened: list[Path] | None = None,
                    name: str = DOUBLE) -> Tweaks:
    """Register backend ``name``; ``opened`` collects every path the backend is asked to open."""
    tweaks = tweaks or Tweaks()

    def opener(path: Path) -> PdfDocument:
        if opened is not None:
            opened.append(Path(path))
        if tweaks.fail_on and Path(path).name == tweaks.fail_on:
            raise ExtractError(tweaks.fail_with.replace("<path>", str(path)))
        with pdfio.use_backend("pdfium"):
            inner = pdfio.open_pdf(path)
        return DoubleDocument(inner, tweaks)

    pdfio.register_backend(name, opener)
    return tweaks


@pytest.fixture
def synthetic(tmp_path: Path) -> Path:
    directory = tmp_path / "synthetic"
    cmp.write_synthetic_set(directory)
    return directory


def run_pair(directory: Path, candidate: str = DOUBLE, **kwargs: Any) -> list[dict[str, Any]]:
    return cmp.compare_entries(
        cmp.entries_from_paths([directory]), "pdfium", candidate, **kwargs
    )


def by_file(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {r["file"]: r for r in records}


# --------------------------------------------------------------------------
# Agreement and each category of difference
# --------------------------------------------------------------------------


def test_faithful_backend_gives_zero_differences(synthetic: Path) -> None:
    register_double()
    records = run_pair(synthetic)
    summary = cmp.summarize(records, "pdfium", DOUBLE)
    assert summary.listed == summary.read == 10
    assert summary.identical == 10 and summary.differing == 0
    assert not summary.by_category
    assert summary.gate_a and summary.gate_b and summary.gate_c
    assert summary.rank1_share == 1.0
    text = cmp.format_summary(summary, records)
    assert "Differing:                       0" in text
    assert "Differing files" not in text
    assert text.count("PASS") == 3 and "FAIL" not in text
    assert "(d)" in text and "not measured here" in text
    # The summary is user-visible output of a public script: no internal task or
    # decision numbers in it.
    assert not re.search(r"SP\d+", text) and "decision" not in text
    assert not re.search(r"SP\d+", json.dumps(summary.to_json()))


def test_synthetic_set_covers_what_extraction_cares_about(synthetic: Path) -> None:
    register_double()
    records = by_file(run_pair(synthetic))
    cands = {f: [c[0] for c in r["ref"]["candidates"]] for f, r in records.items()
             if r["ref"]["error"] is None}
    assert cands[LABELED][0] == LABELED_DOI  # labeled before the earlier unlabeled one
    assert len(cands[LABELED]) == 2
    assert cands["doi_on_page_two.pdf"] == ["10.4321/second.page"]
    assert cands["doi_in_metadata.pdf"] == ["10.7777/in.the.metadata"]
    assert cands["split_doi.pdf"] == ["10.1016/j.example.2020.01.-002"]
    assert cands["two_columns.pdf"] == ["10.9999/two.columns"]
    assert records["no_text_layer.pdf"]["ref"]["has_text_layer"] is False
    assert records["cover_page.pdf"]["ref"]["title_guesses"] == [
        "The real title lives on the second page"
    ]
    assert records["not_a_pdf.pdf"]["ref"]["error"] == "ExtractError: Cannot open PDF <path>"


@pytest.mark.parametrize(
    ("tweaks", "filename", "expected"),
    [
        (Tweaks(drop_dois=True), LABELED, {"doi_candidates.lost"}),
        (Tweaks(extra_doi="10.0000/added"), LABELED, {"doi_candidates.added"}),
        (Tweaks(unlabel=True), LABELED, {"doi_candidates.order_labeled"}),
        (Tweaks(no_text=True), "plain_large_title.pdf", {"has_text_layer"}),
        (Tweaks(page_count_delta=1), "two_columns.pdf", {"page_count"}),
        (Tweaks(title="Another title"), "doi_in_metadata.pdf",
         {"embedded_title", "title_guesses_list"}),
        (Tweaks(author="Somebody Else"), "doi_in_metadata.pdf", {"embedded_author"}),
        (Tweaks(retitle=True), "plain_large_title.pdf",
         {"title_guess_rank1", "title_guesses_list"}),
        (Tweaks(reverse_lines=True), "plain_large_title.pdf", {"text_similarity"}),
        (Tweaks(render_scale=0.5), "two_columns.pdf", {"ocr_render_size"}),
    ],
    ids=["lost", "added", "order_labeled", "text_layer", "page_count", "title", "author",
         "rank1", "similarity", "ocr_size"],
)
def test_broken_backend_is_flagged_in_the_right_category(
    synthetic: Path, tweaks: Tweaks, filename: str, expected: set[str]
) -> None:
    register_double(tweaks)
    records = by_file(run_pair(synthetic))
    found = set(records[filename]["differences"])
    # editing a short page text may or may not also push the similarity under the threshold
    assert found - {"text_similarity"} == expected - {"text_similarity"}
    if "text_similarity" in expected:
        assert "text_similarity" in found
    assert cmp.summarize(records.values(), "pdfium", DOUBLE).differing >= 1


def test_broken_backend_differences_carry_both_values(synthetic: Path) -> None:
    register_double(Tweaks(drop_dois=True))
    rec = by_file(run_pair(synthetic))[LABELED]
    lost = rec["differences"]["doi_candidates.lost"]
    assert lost["dois"] == [LABELED_DOI, "10.5555/plain.first"]
    assert lost["ref"] == [[LABELED_DOI, 1, True], ["10.5555/plain.first", 1, False]]
    assert lost["cand"] == []
    register_double(Tweaks(page_count_delta=2))
    rec = by_file(run_pair(synthetic))["two_columns.pdf"]
    assert rec["differences"]["page_count"] == {"ref": 1, "cand": 3}
    register_double(Tweaks(render_scale=0.5))
    rec = by_file(run_pair(synthetic))["two_columns.pdf"]
    ref_size, cand_size = rec["differences"]["ocr_render_size"].values()
    assert ref_size == [2480, 3509] and cand_size == [1240, 1755]


def test_text_similarity_threshold_and_numbers(synthetic: Path) -> None:
    register_double(Tweaks(reverse_lines=True))
    rec = by_file(run_pair(synthetic))["plain_large_title.pdf"]
    detail = rec["differences"]["text_similarity"]
    assert detail["threshold"] == cmp.TEXT_SIMILARITY_THRESHOLD
    assert max(detail["similarity"]) < cmp.TEXT_SIMILARITY_THRESHOLD
    assert rec["similarity"] == detail["similarity"]
    # a stricter threshold flags a file the default accepts, and vice versa
    register_double()
    assert not any(r["differences"] for r in run_pair(synthetic, threshold=1.0))


def test_matched_doi_moving_is_reported(synthetic: Path) -> None:
    register_double(Tweaks(extra_doi="10.0000/added", extra_first=True))
    entry = cmp.Entry(LABELED, synthetic / LABELED, "db", matched_doi=LABELED_DOI)
    records = cmp.compare_entries([entry], "pdfium", DOUBLE)
    diffs = records[0]["differences"]
    assert diffs["doi_matched_position"] == {"ref": 0, "cand": 1, "doi": LABELED_DOI}
    assert "doi_candidates.added" in diffs and "doi_candidates.lost" not in diffs
    summary = cmp.summarize(records, "pdfium", DOUBLE)
    assert summary.gate_a_moved == 1 and summary.gate_a_lost == 0 and not summary.gate_a
    assert summary.matched_files == 1
    # without a matched DOI the position is not judged
    entry = cmp.Entry(LABELED, synthetic / LABELED, "paths")
    diffs = cmp.compare_entries([entry], "pdfium", DOUBLE)[0]["differences"]
    assert "doi_matched_position" not in diffs


def test_lost_doi_fails_gate_a_and_a_candidate_error_counts_as_lost(synthetic: Path) -> None:
    register_double(Tweaks(drop_dois=True))
    summary = cmp.summarize(run_pair(synthetic), "pdfium", DOUBLE)
    assert summary.gate_a_lost >= 1 and not summary.gate_a
    register_double(Tweaks(fail_on=LABELED))
    records = run_pair(synthetic)
    assert by_file(records)[LABELED]["differences"].keys() == {"error"}
    summary = cmp.summarize(records, "pdfium", DOUBLE)
    assert summary.gate_a_lost == 1 and not summary.gate_a
    assert summary.gate_b_bad == 1 and not summary.gate_b


def test_errors_are_compared_by_kind(synthetic: Path) -> None:
    # both fail the same way on the corrupt files: no difference
    register_double()
    records = by_file(run_pair(synthetic))
    assert records["not_a_pdf.pdf"]["differences"] == {}
    assert records["empty_file.pdf"]["differences"] == {}
    # one side raises on a readable file
    register_double(Tweaks(fail_on="two_columns.pdf"))
    diff = by_file(run_pair(synthetic))["two_columns.pdf"]["differences"]
    assert diff["error"]["ref"] is None
    assert diff["error"]["cand"] == "ExtractError: Cannot open PDF <path>"
    # both fail but with different ExtractError messages
    register_double(Tweaks(fail_on="not_a_pdf.pdf", fail_with="PDF is password protected: <path>"))
    diff = by_file(run_pair(synthetic))["not_a_pdf.pdf"]["differences"]
    assert diff["error"]["ref"] == "ExtractError: Cannot open PDF <path>"
    assert diff["error"]["cand"] == "ExtractError: PDF is password protected"
    assert str(synthetic) not in json.dumps(diff)  # the file path is scrubbed from messages


def test_title_agreement_gate_is_95_percent() -> None:
    def record(rank1_differs: bool) -> dict[str, Any]:
        ref = cmp.Probe(title_guesses=["A title"], page_texts=("x",))
        cand = cmp.Probe(title_guesses=["Other"] if rank1_differs else ["A title"],
                         page_texts=("x",))
        diffs, sim = cmp.compare_probes(ref, cand)
        return {"type": "file", "file": "f", "status": cmp.STATUS_COMPARED,
                "ref": ref.to_json(), "cand": cand.to_json(), "similarity": sim,
                "differences": diffs}

    ok = [record(False)] * 19 + [record(True)]
    s = cmp.summarize(ok, "a", "b")
    assert (s.rank1_equal, s.rank1_compared, s.rank1_share) == (19, 20, 0.95) and s.gate_c
    bad = [record(False)] * 18 + [record(True)] * 2
    s = cmp.summarize(bad, "a", "b")
    assert s.rank1_share == 0.9 and not s.gate_c
    assert "FAIL" in cmp.format_summary(s, bad)
    assert not cmp.summarize([], "a", "b").gate_c  # nothing compared is not a pass


# --------------------------------------------------------------------------
# Comparison helpers
# --------------------------------------------------------------------------


def test_text_similarity_normalises_and_scores() -> None:
    assert cmp.text_similarity("", "") == 1.0
    assert cmp.text_similarity("some text", "") == 0.0
    assert cmp.text_similarity("same   text\n here", "same text here") == 1.0
    assert cmp.text_similarity("ﬁnd the arti\xadcle", "find the article") == 1.0
    assert cmp.text_similarity("a b c d e f g h", "h g f e d c b a") < 0.5
    assert 0.5 < cmp.text_similarity("one two three four", "one two three five") < 1.0


def test_error_kind_scrubs_the_path() -> None:
    path = Path("C:/lib/a paper.pdf")
    exc = ExtractError(f"Cannot open PDF {path}: library words")
    assert cmp.error_kind(exc, path) == "ExtractError: Cannot open PDF <path>"
    assert cmp.error_kind(ValueError("x"), path) == "ValueError"


# --------------------------------------------------------------------------
# Cloud-only files are never opened
# --------------------------------------------------------------------------


@pytest.mark.parametrize("bit", [0x1000, 0x40000, 0x400000],
                         ids=["offline", "recall_on_open", "recall_on_data_access"])
def test_cloud_only_placeholder_is_skipped_and_never_opened(
    synthetic: Path, tmp_path: Path, bit: int
) -> None:
    opened: list[Path] = []
    register_double(opened=opened)
    placeholder = tmp_path / "placeholder.pdf"
    placeholder.write_bytes((synthetic / "two_columns.pdf").read_bytes())
    local = synthetic / "two_columns.pdf"
    entries = [cmp.Entry("placeholder.pdf", placeholder, "paths"),
               cmp.Entry("local.pdf", local, "paths")]

    def attributes_of(path: Path) -> int:  # a simulated OneDrive placeholder
        return 0x20 | bit if path == placeholder else 0x20

    # the reference backend is recorded as well
    register_double(opened=opened, name="recorder")
    records = cmp.compare_entries(entries, "recorder", DOUBLE, attributes_of=attributes_of)
    assert [r["status"] for r in records] == [cmp.STATUS_CLOUD_ONLY, cmp.STATUS_COMPARED]
    assert "ref" not in records[0] and "differences" not in records[0]
    assert placeholder not in opened and opened.count(local) == 4  # 2 backends x (extract + ocr)
    summary = cmp.summarize(records, "recorder", DOUBLE)
    assert summary.skipped[cmp.STATUS_CLOUD_ONLY] == 1 and summary.read == 1
    assert "skipped, cloud-only:        1" in cmp.format_summary(summary, records)


def test_missing_and_local_files_are_classified(tmp_path: Path) -> None:
    here = tmp_path / "a.pdf"
    here.write_bytes(b"x")
    assert cmp.classify_path(here) == "local"
    assert cmp.classify_path(tmp_path / "gone.pdf") == "missing"

    def broken(path: Path) -> int:
        raise PermissionError("no")

    assert cmp.classify_path(here, broken) == "unreadable"
    register_double()
    records = cmp.compare_entries(
        [cmp.Entry("gone.pdf", tmp_path / "gone.pdf", "db"), cmp.Entry("bad", None, "db")],
        "pdfium", DOUBLE)
    assert [r["status"] for r in records] == [cmp.STATUS_MISSING, cmp.STATUS_BAD_PATH]


def test_limit_counts_files_read_not_files_skipped(synthetic: Path, tmp_path: Path) -> None:
    opened: list[Path] = []
    register_double(opened=opened)
    cloud = tmp_path / "cloud.pdf"
    cloud.write_bytes(b"x")
    entries = [cmp.Entry("cloud.pdf", cloud, "paths")] + cmp.entries_from_paths([synthetic])
    records = cmp.compare_entries(
        entries, "pdfium", DOUBLE, limit=2,
        attributes_of=lambda p: 0x400000 if p == cloud else 0)
    assert [r["status"] for r in records].count(cmp.STATUS_COMPARED) == 2
    assert records[0]["status"] == cmp.STATUS_CLOUD_ONLY and len(records) == 3


# --------------------------------------------------------------------------
# The database copy
# --------------------------------------------------------------------------


def make_db_copy(tmp_path: Path, synthetic: Path) -> tuple[Path, Path]:
    """A temp DB with files rows for some synthetic PDFs (relative to a temp root)."""
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    for name in (LABELED, "two_columns.pdf"):
        (root / "sub" / name).write_bytes((synthetic / name).read_bytes())
    (root / "sub" / "placeholder.pdf").write_bytes(b"PLACEHO")  # 7 bytes: made cloud-only below
    db_path = tmp_path / "copy" / "copy.sqlite"
    conn = db.open_db(db_path)
    with conn:
        conn.execute("INSERT INTO items(id, title, doi, status) VALUES (1, 'T', ?, 'matched')",
                     (LABELED_DOI.upper(),))
        conn.execute("INSERT INTO items(id, title, doi, status) VALUES (2, 'U', NULL, 'new')")
        for n, (rel, item) in enumerate([
            ("sub/" + LABELED, 1), ("sub/two_columns.pdf", 2), ("sub/placeholder.pdf", None),
            ("sub/not_on_disk.pdf", None),
        ], 1):
            conn.execute(
                "INSERT INTO files(id, item_id, rel_path, original_filename, size, mtime_ns) "
                "VALUES (?, ?, ?, ?, 1, 1)", (n, item, rel, rel.rsplit("/", 1)[1]))
    conn.close()
    return db_path, root


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_read_db_files_resolves_under_the_root_and_is_read_only(
    tmp_path: Path, synthetic: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path, root = make_db_copy(tmp_path, synthetic)
    before = (sha(db_path), db_path.stat().st_mtime_ns)
    seen: list[tuple[Any, Any]] = []
    real_connect = sqlite3.connect

    def spy(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        seen.append((args, kwargs))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(cmp.sqlite3, "connect", spy)
    entries = cmp.read_db_files(db_path, root)
    assert len(seen) == 1
    (uri,), kwargs = seen[0]
    assert uri.startswith("file:") and uri.endswith("?mode=ro") and kwargs == {"uri": True}
    assert [e.label for e in entries] == [
        "sub/" + LABELED, "sub/two_columns.pdf", "sub/placeholder.pdf", "sub/not_on_disk.pdf"]
    assert entries[0].path == root / "sub" / LABELED
    assert [e.matched_doi for e in entries] == [LABELED_DOI, None, None, None]
    assert all(e.source == "db" for e in entries)
    assert (sha(db_path), db_path.stat().st_mtime_ns) == before  # the database file is untouched
    # SQLite may create its own -wal / -shm side files to read a WAL database; nothing else
    assert {p.name for p in db_path.parent.iterdir()} - {"copy.sqlite-wal", "copy.sqlite-shm"} == {
        "copy.sqlite"}


def test_main_on_a_db_copy_end_to_end(
    tmp_path: Path, synthetic: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path, root = make_db_copy(tmp_path, synthetic)
    register_double()
    real = cmp.file_attributes
    monkeypatch.setattr(  # the 7-byte file is a OneDrive placeholder
        cmp, "file_attributes", lambda st: 0x400000 if st.st_size == 7 else real(st))
    out = tmp_path / "out" / "report.jsonl"
    status = cmp.main(["--db", str(db_path), "--root", str(root), "--out", str(out),
                       "--reference", "pdfium", "--candidate", DOUBLE, "--check-gate"])
    assert status == 0
    lines = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert [ln["type"] for ln in lines] == ["header", "file", "file", "file", "file", "summary"]
    files = lines[1:5]
    assert [f["status"] for f in files] == [
        cmp.STATUS_COMPARED, cmp.STATUS_COMPARED, cmp.STATUS_CLOUD_ONLY, cmp.STATUS_MISSING]
    assert files[0]["matched_doi"] == LABELED_DOI
    summary = lines[-1]
    assert summary["read"] == 2 and summary["identical"] == 2
    assert summary["skipped"] == {cmp.STATUS_CLOUD_ONLY: 1, cmp.STATUS_MISSING: 1}
    text = capsys.readouterr().out
    assert "skipped, cloud-only:        1" in text and "skipped, missing:           1" in text
    assert out.with_name("report.summary.txt").read_text(encoding="utf-8") == text.split("Report:")[0]


def test_db_needs_a_root(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    status = cmp.main(["--db", str(tmp_path / "copy.sqlite")])
    assert status == 2
    assert "--root" in capsys.readouterr().err


def test_config_supplies_the_root_and_is_only_read(
    tmp_path: Path, synthetic: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path, root = make_db_copy(tmp_path, synthetic)
    cfg = tmp_path / "config.local.toml"
    cfg.write_text(
        f'onedrive_root = "{root.as_posix()}"\nmailto = "a@example.org"\nwatched_folders = []\n'
        f'db_path = "{(tmp_path / "other.sqlite").as_posix()}"\n', encoding="utf-8")
    before = sha(cfg)
    register_double()
    out = tmp_path / "r.jsonl"
    assert cmp.main(["--db", str(db_path), "--config", str(cfg), "--out", str(out),
                     "--reference", "pdfium", "--candidate", DOUBLE]) == 0
    assert sha(cfg) == before and not (tmp_path / "other.sqlite").exists()
    # the config's db_path is protected even though it is a temp file
    assert cmp.main(["--db", str(tmp_path / "other.sqlite"), "--config", str(cfg)]) == 2
    assert "live database" in capsys.readouterr().err


# --------------------------------------------------------------------------
# The live database is refused
# --------------------------------------------------------------------------


@pytest.fixture
def no_database_may_be_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: Any, **kwargs: Any) -> None:
        raise AssertionError(f"sqlite3.connect called: {args}")

    monkeypatch.setattr(cmp.sqlite3, "connect", refuse)
    monkeypatch.setattr(db, "open_db", refuse)
    monkeypatch.setattr(db, "connect", refuse)


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm"])
def test_live_database_of_the_repo_root_is_refused(
    tmp_path: Path, suffix: str, capsys: pytest.CaptureFixture[str],
    no_database_may_be_opened: None,
) -> None:
    live = REPO_ROOT / ("refdiver.sqlite" + suffix)
    for spelling in (live, REPO_ROOT / "scripts" / ".." / live.name,
                     REPO_ROOT / live.name.upper()):
        assert cmp.main(["--db", str(spelling), "--root", str(tmp_path)]) == 2
        err = capsys.readouterr().err
        assert "live database" in err and "copy" in err


def test_a_link_to_the_live_file_is_refused(tmp_path: Path) -> None:
    live = tmp_path / "live" / "refdiver.sqlite"
    live.parent.mkdir()
    live.write_bytes(b"not really a database")
    link = tmp_path / "somewhere" / "innocent-name.sqlite"
    link.parent.mkdir()
    try:
        os.link(live, link)
    except OSError:
        pytest.skip("hard links are not available here")
    with pytest.raises(cmp.LiveDatabaseError):
        cmp.refuse_live_db(link, extra_protected=[live])
    cmp.refuse_live_db(tmp_path / "copy.sqlite", extra_protected=[live])  # a real copy is fine
    assert live.read_bytes() == b"not really a database"


def test_a_copy_next_to_the_live_database_is_allowed() -> None:
    cmp.refuse_live_db(REPO_ROOT / "refdiver-copy.sqlite")
    cmp.refuse_live_db(REPO_ROOT / "refdiver.bak-20261019-154530.sqlite")


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------


def test_main_writes_report_and_summary_without_page_text(
    tmp_path: Path, synthetic: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    register_double(Tweaks(drop_dois=True))
    out = tmp_path / "report.jsonl"
    status = cmp.main(["--paths", str(synthetic), "--reference", "pdfium", "--candidate", DOUBLE, "--out", str(out)])
    assert status == 0  # differences are the point; only --check-gate turns them into 1
    report = out.read_text(encoding="utf-8")
    lines = [json.loads(line) for line in report.splitlines()]
    assert lines[0]["type"] == "header" and lines[-1]["type"] == "summary"
    assert lines[-1]["by_category"]["doi_candidates.lost"] >= 1 and lines[-1]["gate"]["a_pass"] is False
    assert "Body text of the paper" not in report and "Left column line" not in report
    shown = capsys.readouterr().out
    assert "Differing files" in shown and LABELED in shown
    assert "doi_candidates.lost" in shown and LABELED_DOI in shown
    assert cmp.main(["--paths", str(synthetic), "--reference", "pdfium", "--candidate", DOUBLE, "--out", str(out),
                     "--check-gate"]) == 1
    register_double()
    assert cmp.main(["--paths", str(synthetic), "--reference", "pdfium", "--candidate", DOUBLE, "--out", str(out),
                     "--check-gate"]) == 0
    capsys.readouterr()


def test_synthetic_set_is_the_default_source_and_is_cleaned_up(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    register_double()
    out = tmp_path / "r.jsonl"
    assert cmp.main(["--reference", "pdfium", "--candidate", DOUBLE, "--out", str(out)]) == 0
    records = [json.loads(ln) for ln in out.read_text(encoding="utf-8").splitlines()]
    synthetic_files = [r for r in records if r.get("source") == "synthetic"]
    assert len(synthetic_files) == 10
    assert "Files listed:                 10" in capsys.readouterr().out
    assert cmp.main(["--reference", "pdfium", "--candidate", DOUBLE, "--out", str(out), "--limit", "3"]) == 0
    assert "read:                       3" in capsys.readouterr().out


def test_missing_library_or_unknown_backend_exits_2_with_a_message(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    real_find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        cmp.importlib.util, "find_spec",
        lambda name, *a: None if name == "pypdfium2" else real_find_spec(name, *a))
    assert cmp.main(["--reference", "pdfium"]) == 2
    err = capsys.readouterr().err
    assert "pypdfium2" in err and "not installed" in err
    monkeypatch.undo()
    assert cmp.main(["--reference", "pdfium", "--candidate", "no-such-backend"]) == 2
    assert "no-such-backend" in capsys.readouterr().err


def test_help_describes_the_gate_and_the_inputs(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stop:
        cmp.main(["--help"])
    assert stop.value.code == 0
    text = capsys.readouterr().out
    for word in ("--db", "--root", "mode=ro", "cloud-only", "The extraction gate",
                 "dry re-run", "doi_candidates.lost", "TEXT_SIMILARITY_THRESHOLD"):
        assert word in text
    assert not re.search(r"SP\d+", text) and "decision" not in text  # public help text


# --------------------------------------------------------------------------
# The real second backend and reportlab PDFs
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# A backend module from outside the repo (--reference-module / --candidate-module)
# --------------------------------------------------------------------------

EXTERNAL_MODULE = """
from pathlib import Path

from refdiver import pdfio

BACKEND_NAME = {name!r}


def open_pdf(path: Path) -> pdfio.PdfDocument:
    with pdfio.use_backend("pdfium"):
        return pdfio.open_pdf(path)
"""


def write_external(path: Path, name: str = "external-ref") -> Path:
    path.write_text(EXTERNAL_MODULE.format(name=name), encoding="utf-8")
    return path


@pytest.fixture
def clean_registry():
    """Backends registered by a test are removed again."""
    before = dict(pdfio._OPENERS)
    yield
    pdfio._OPENERS.clear()
    pdfio._OPENERS.update(before)


def test_a_reference_module_is_loaded_registered_and_used(
    tmp_path: Path, synthetic: Path, clean_registry: None, capsys: pytest.CaptureFixture[str]
) -> None:
    pytest.importorskip("pypdfium2", reason="pypdfium2 is not installed; the pdfium backend needs it")
    module = write_external(tmp_path / "ext.py")
    out = tmp_path / "r.jsonl"
    status = cmp.main(["--reference-module", str(module), "--paths", str(synthetic),
                       "--out", str(out), "--check-gate"])
    assert status == 0
    lines = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert lines[0]["reference"] == "external-ref" and lines[0]["candidate"] == "pdfium"
    assert lines[-1]["read"] == 10 and lines[-1]["identical"] == 10
    assert "reference = external-ref, candidate = pdfium" in capsys.readouterr().out
    assert "external-ref" in pdfio._OPENERS


def test_the_backend_name_defaults_to_the_file_name(
    tmp_path: Path, clean_registry: None
) -> None:
    module = tmp_path / "other_backend.py"
    module.write_text(
        "from refdiver import pdfio\n\ndef open_pdf(path):\n    raise pdfio.ExtractError('no')\n",
        encoding="utf-8",
    )
    assert cmp.load_backend_module(module) == "other_backend"
    assert "other_backend" in pdfio._OPENERS


@pytest.mark.parametrize("problem", ["missing", "no_open_pdf", "taken", "import_error", "bad_name"])
def test_a_bad_backend_module_is_a_setup_error(
    tmp_path: Path, clean_registry: None, problem: str
) -> None:
    module = tmp_path / "bad.py"
    sources = {
        "no_open_pdf": "X = 1\n",
        "taken": "BACKEND_NAME = 'pdfium'\ndef open_pdf(path): ...\n",
        "import_error": "import a_library_that_is_not_installed_anywhere\n",
        "bad_name": "BACKEND_NAME = 3\ndef open_pdf(path): ...\n",
    }
    if problem != "missing":
        module.write_text(sources[problem], encoding="utf-8")
    with pytest.raises(cmp.SetupError):
        cmp.load_backend_module(module)
    assert "bad" not in pdfio._OPENERS


def test_main_reports_module_and_option_mistakes_with_status_2(
    tmp_path: Path, clean_registry: None, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cmp.main([]) == 2  # no reference at all
    assert "--reference" in capsys.readouterr().err
    module = write_external(tmp_path / "ext.py")
    assert cmp.main(["--reference", "pdfium", "--reference-module", str(module)]) == 2
    assert "not both" in capsys.readouterr().err
    assert cmp.main(["--reference-module", str(tmp_path / "nope.py")]) == 2
    assert "not a file" in capsys.readouterr().err


def test_reportlab_pdfs_through_the_harness(tmp_path: Path) -> None:
    pytest.importorskip("reportlab", reason="reportlab is not installed; pdfmaker needs it")
    from tests.pdfmaker import TextRun, lines_page, png_size, write_pdf, write_png_pdf

    folder = tmp_path / "rl"
    write_pdf(folder / "paper.pdf", [
        [TextRun("A reportlab title that is quite large", 50, 80, size=18, bold=True),
         TextRun("doi: 10.2468/rl.paper", 50, 120)],
        lines_page(["second page https://doi.org/10.1357/second"]),
    ], metadata={"title": "RL meta", "author": "R. Lab"})
    png = pdfio_png(tmp_path)
    write_png_pdf(folder / "scan.pdf", png, 300, 400)
    register_double()
    records = by_file(run_pair(folder))
    assert [c[0] for c in records["paper.pdf"]["ref"]["candidates"]] == [
        "10.2468/rl.paper", "10.1357/second"]
    assert records["paper.pdf"]["ref"]["author"] == "R. Lab"
    assert records["scan.pdf"]["ref"]["has_text_layer"] is False
    assert records["scan.pdf"]["ref"]["ocr"] == list(png_size(cmp_render(folder / "scan.pdf")))
    assert all(not r["differences"] for r in records.values())


def pdfio_png(tmp_path: Path) -> bytes:
    """A small PNG made by rendering a page with the pdfium backend (any PNG would do)."""
    from tests.pdfmaker import lines_page, write_pdf

    source = write_pdf(tmp_path / "png-source.pdf", [lines_page(["x"])], page_size=(60, 80))
    with pdfio.use_backend("pdfium"), pdfio.open_pdf(source) as doc:
        return doc.render_page(0, 1.0)


def cmp_render(path: Path) -> bytes:
    """The page-1 OCR render of ``path`` as PNG bytes (what the harness measures)."""
    from refdiver import ocr

    sizes: list[bytes] = []

    class Engine:
        def recognize(self, image_path: Path) -> list[ocr.OcrLine]:
            sizes.append(Path(image_path).read_bytes())
            return []

    with pdfio.use_backend("pdfium"):
        ocr.ocr_first_page(path, Engine())
    return sizes[0]
