"""``retitle``, the title-search retry over the needs_review backlog.

Generated PDFs in a temp OneDrive root and a fake Crossref; nothing touches
the network, the real library or the real database.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from refdiver import __main__ as cli
from refdiver import db, pipeline, retitle, scan
from refdiver.crossref import CrossrefClient
from refdiver.retitle import run_retitle
from tests.test_pipeline_title import (
    DOI_T,
    META_T,
    TITLE,
    FakeCrossref,
    article_page,
    hit,
    make_pdf,
)
from tests.test_scan import OpenGuard


@pytest.fixture
def conn():
    connection = db.open_db(":memory:")
    yield connection
    connection.close()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "OneDrive"


def add(conn, root: Path, name: str, title: str = TITLE, pages: list | None = None) -> str:
    """Add a PDF and run the pipeline so it is a needs_review item without a suggestion."""
    make_pdf(root / name, pages if pages is not None else [article_page(title)])
    pipeline.run_pipeline(conn, root, [""], FakeCrossref({}))
    row = db.get_file_by_path(conn, name)
    item = db.get_item(conn, row["item_id"])
    assert item["status"] == "needs_review" and not item["suggested_doi"]
    return name


def item_of(conn, rel: str) -> dict[str, Any]:
    return db.get_item(conn, db.get_file_by_path(conn, rel)["item_id"])


def records(conn) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM api_cache WHERE source = ?", (retitle.ATTEMPT_SOURCE,)).fetchall()


def snapshot(conn, skip: tuple[str, ...] = ("api_cache",)) -> dict[str, list[tuple]]:
    """Every row of every table except ``skip`` (the acceptance check for a dry run)."""
    tables = [
        r[0]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")
        if r[0] not in skip and not r[0].startswith("sqlite_")
    ]
    return {
        t: sorted((tuple(r) for r in conn.execute(f'SELECT * FROM "{t}"')), key=repr) for t in tables
    }


def mark_cloud_only(monkeypatch, root: Path, rels: set[str], bits: int = 0x400000) -> None:
    """Make ``scan.file_attributes`` report cloud-only bits for these files (size, mtime match)."""
    marked = {((root / r).stat().st_size, (root / r).stat().st_mtime_ns) for r in rels}
    real = scan.file_attributes
    monkeypatch.setattr(
        scan, "file_attributes",
        lambda st: real(st) | (bits if (st.st_size, st.st_mtime_ns) in marked else 0),
    )


# --- outcomes -------------------------------------------------------------------------


def test_match_is_applied_to_the_existing_item(conn, root) -> None:
    rel = add(conn, root, "a.pdf")
    item_id = db.get_file_by_path(conn, rel)["item_id"]
    search = FakeCrossref({"*": [hit()]})

    result = run_retitle(conn, root, search)

    (entry,) = result.entries
    assert entry.outcome == retitle.OUTCOME_MATCHED and entry.applied and not entry.dry_run
    item = item_of(conn, rel)
    assert item["id"] == item_id  # the same item, not a new one
    assert item["status"] == "matched" and item["doi"] == DOI_T and item["suggested_doi"] is None
    assert [a["family"] for a in item["authors"]] == ["Smith", "Jones"]
    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 1
    (record,) = records(conn)
    assert json.loads(record["response"])["outcome"] == "matched"
    assert "matched:        1" in retitle.format_summary(result)


def test_hit_failing_a_guard_becomes_the_suggestion(conn, root) -> None:
    rel = add(conn, root, "a.pdf")
    result = run_retitle(conn, root, FakeCrossref({"*": [hit(type="book")]}))

    (entry,) = result.entries
    assert entry.outcome == retitle.OUTCOME_SUGGESTED and entry.applied
    item = item_of(conn, rel)
    assert item["status"] == "needs_review" and item["doi"] is None
    assert item["suggested_doi"] == DOI_T


def test_doi_owned_by_another_item_is_only_suggested(conn, root) -> None:
    rel = add(conn, root, "a.pdf")
    db.insert_item(conn, title="Other copy", doi=DOI_T, status="matched")
    run_retitle(conn, root, FakeCrossref({"*": [hit()]}))
    item = item_of(conn, rel)
    assert item["status"] == "needs_review" and item["suggested_doi"] == DOI_T


def test_the_item_itself_does_not_count_as_the_doi_owner(conn, root) -> None:
    rel = add(conn, root, "a.pdf")
    with conn:
        db.update_item(conn, db.get_file_by_path(conn, rel)["item_id"], doi=DOI_T)
    result = run_retitle(conn, root, FakeCrossref({"*": [hit()]}))
    assert [e.outcome for e in result.entries] == [retitle.OUTCOME_MATCHED]


def test_items_with_a_suggestion_or_already_matched_are_not_candidates(conn, root) -> None:
    add(conn, root, "a.pdf")
    run_retitle(conn, root, FakeCrossref({"*": [hit(type="book")]}))  # now has a suggestion
    other = db.insert_item(conn, title="x", status="matched")
    assert retitle.candidate_items(conn) == []
    assert other  # silence "unused"
    search = FakeCrossref({"*": [hit()]})
    result = run_retitle(conn, root, search)
    assert search.searches == [] and result.entries == []


# --- already tried ----------------------------------------------------------------------


def test_nothing_found_is_recorded_and_not_retried(conn, root) -> None:
    rel = add(conn, root, "a.pdf")
    search = FakeCrossref({})
    first = run_retitle(conn, root, search)
    assert [e.outcome for e in first.entries] == [retitle.OUTCOME_NOTHING]
    assert len(search.searches) == 1
    assert item_of(conn, rel)["suggested_doi"] is None  # still a candidate by the query alone

    second = run_retitle(conn, root, search)
    assert len(search.searches) == 1  # nothing was searched again
    assert second.entries == [] and second.skipped_tried == 1
    assert "skipped, already tried: 1" in retitle.format_summary(second)


def test_no_title_on_page_one_is_recorded_and_not_reread(conn, root, monkeypatch) -> None:
    rel = add(conn, root, "scanned.pdf", pages=[[]])  # a page without text: no title guess
    search = FakeCrossref({"*": [hit()]})

    first = run_retitle(conn, root, search)
    assert [e.outcome for e in first.entries] == [retitle.OUTCOME_NO_GUESS]
    assert search.searches == []  # nothing to search for
    assert "no title on page 1: 1" in retitle.format_summary(first)

    reads: list[str] = []
    real = retitle.extract_pdf
    monkeypatch.setattr(retitle, "extract_pdf", lambda p: reads.append(p) or real(p))
    second = run_retitle(conn, root, search)
    assert reads == [] and second.skipped_tried == 1 and item_of(conn, rel)["status"] == "needs_review"


def test_a_changed_file_is_tried_again(conn, root) -> None:
    rel = add(conn, root, "a.pdf")
    search = FakeCrossref({})
    run_retitle(conn, root, search)
    assert len(search.searches) == 1

    path = root / rel
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    # Until a scan records the new mtime the old record still applies.
    assert run_retitle(conn, root, search).skipped_tried == 1
    scan.scan_folder(conn, root, "")
    again = run_retitle(conn, root, search)
    assert len(search.searches) == 2 and len(again.entries) == 1
    assert len(records(conn)) == 2  # old version's record stays, harmlessly


def test_crossref_failure_is_not_recorded_and_is_retried(conn, root) -> None:
    rel = add(conn, root, "a.pdf")
    search = FakeCrossref({"*": [hit()]})
    search.failing_queries.add("*")

    result = run_retitle(conn, root, search)
    assert result.failed == [rel] and result.entries == []
    assert records(conn) == []
    assert item_of(conn, rel)["status"] == "needs_review"
    assert "lookup failed (will retry): 1" in retitle.format_summary(result)

    search.failing_queries.clear()
    again = run_retitle(conn, root, search)
    assert [e.outcome for e in again.entries] == [retitle.OUTCOME_MATCHED]


def test_circuit_breaker_stops_after_repeated_crossref_failures(conn, root) -> None:
    for n in range(5):
        add(conn, root, f"p{n}.pdf", title=f"Distinct Title Number {n} About Polymers")
    search = FakeCrossref({})
    search.failing_queries.add("*")
    result = run_retitle(conn, root, search)
    assert pipeline.CROSSREF_BREAKER_THRESHOLD == 3
    assert len(result.failed) == 3 and len(search.searches) == 3
    assert result.stopped_early and "3 times in a row" in result.stopped_early
    assert records(conn) == []


def test_a_completed_search_resets_the_failure_count(conn, root) -> None:
    for n in range(4):
        add(conn, root, f"p{n}.pdf", title=f"Distinct Title Number {n} About Polymers")

    class Flaky(FakeCrossref):
        def search_title(self, title, author=None, rows=5):
            self.searches.append((title, author, rows))
            if len(self.searches) % 2 == 1:
                raise retitle.CrossrefError("flaky")
            return []

    result = run_retitle(conn, root, Flaky({}))
    assert result.stopped_early is None
    assert len(result.failed) == 2 and len(result.entries) == 2


def test_unexpected_read_errors_are_counted_and_given_up(conn, root, monkeypatch) -> None:
    rel = add(conn, root, "a.pdf")

    def boom(path):
        raise RuntimeError("pdf reader exploded")

    monkeypatch.setattr(retitle, "extract_pdf", boom)
    search = FakeCrossref({})
    for attempt in range(1, retitle.MAX_ATTEMPTS + 1):
        result = run_retitle(conn, root, search)
        assert result.errors and f"attempt {attempt} of {retitle.MAX_ATTEMPTS}" in result.errors[0][1]
    final = run_retitle(conn, root, search)
    assert final.errors == [] and final.skipped_tried == 1
    assert search.searches == [] and item_of(conn, rel)["status"] == "needs_review"


# --- dry run ---------------------------------------------------------------------------


def test_dry_run_writes_nothing_and_a_real_run_then_works(conn, root) -> None:
    add(conn, root, "a.pdf")
    add(conn, root, "b.pdf", title="Another Distinct Paper About Rubber Elasticity")
    search = FakeCrossref({TITLE: [hit()], "*": [hit(doi="10.9/b", type="book",
                                                      title="Another Distinct Paper About Rubber Elasticity")]})
    before = snapshot(conn, skip=())  # every table, api_cache included

    result = run_retitle(conn, root, search, dry_run=True)

    assert snapshot(conn, skip=()) == before
    assert records(conn) == []
    assert [(e.outcome, e.applied, e.dry_run) for e in result.entries] == [
        (retitle.OUTCOME_MATCHED, False, True),
        (retitle.OUTCOME_SUGGESTED, False, True),
    ]
    summary = retitle.format_summary(result)
    assert "dry run" in summary and "(would be set to matched)" in summary

    # A dry run does not use up the attempt: the real run finds the same things.
    real = run_retitle(conn, root, search)
    assert [(e.outcome, e.applied) for e in real.entries] == [
        (retitle.OUTCOME_MATCHED, True),
        (retitle.OUTCOME_SUGGESTED, True),
    ]


def test_dry_run_with_the_real_client_changes_only_api_cache(conn, root) -> None:
    add(conn, root, "a.pdf")
    work = {
        "DOI": DOI_T, "title": [META_T["title"]], "type": "journal-article",
        "author": [{"family": "Smith", "given": "Jane A."}],
        "issued": {"date-parts": [[1991]]}, "container-title": ["Macromolecules"], "score": 80,
    }
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"message": {"items": [work]}})

    client = CrossrefClient(
        conn, "me@example.org", client=httpx.Client(transport=httpx.MockTransport(handler)),
        min_interval=0, sleep=lambda s: None,
    )
    before = snapshot(conn)  # all tables except api_cache

    result = run_retitle(conn, root, client, dry_run=True)

    assert [e.outcome for e in result.entries] == [retitle.OUTCOME_MATCHED]
    assert snapshot(conn) == before
    assert conn.execute("SELECT COUNT(*) FROM api_cache").fetchone()[0] == 1  # the search response
    assert records(conn) == []
    # The real run then needs no network: the response is cached.
    n = len(requests)
    run_retitle(conn, root, client)
    assert len(requests) == n == 1
    assert item_of(conn, "a.pdf")["status"] == "matched"


def test_dry_report_shows_title_type_similarity_and_failed_guards(conn, root) -> None:
    add(conn, root, "a.pdf")
    near = hit(type="book", title=TITLE + " and Other Things")
    result = run_retitle(conn, root, FakeCrossref({"*": [near, hit(doi="10.9/x", title="Unrelated Soil Study")]}),
                         dry_run=True)
    (entry,) = result.entries
    text = retitle.format_entry(entry)
    assert "a.pdf" in text and "SUGGESTION (would store as suggested_doi)" in text
    assert DOI_T in text and TITLE + " and Other Things" in text
    assert "type:     book" in text and "similarity: 0." in text
    assert "(f) Crossref type allowed for a match" in text
    assert "(a) title close to the guess: 0." in text
    assert f"< {pipeline.TITLE_SIMILARITY_MIN:.2f}" in text
    assert "also:     10.9/x" in text
    assert "MATCH" in retitle.format_entry(
        run_retitle(conn, root, FakeCrossref({"*": [hit()]}), dry_run=True).entries[0]
    )


# --- OneDrive policy ----------------------------------------------------------------------


def test_cloud_only_file_is_never_opened_or_recorded(conn, root, monkeypatch) -> None:
    add(conn, root, "local.pdf")
    add(conn, root, "cloud.pdf", title="Cloud Resident Paper About Gel Networks")
    mark_cloud_only(monkeypatch, root, {"cloud.pdf"})
    OpenGuard(monkeypatch, {"cloud.pdf"})  # any Python-level open of it fails the test
    reads: list[str] = []
    real = retitle.extract_pdf
    monkeypatch.setattr(retitle, "extract_pdf", lambda p: reads.append(Path(p).name) or real(p))
    search = FakeCrossref({"*": [hit()]})

    result = run_retitle(conn, root, search)

    assert result.cloud_only == ["cloud.pdf"]
    assert reads == ["local.pdf"]  # the PDF library opens files in C, so extract_pdf is watched too
    assert [e.rel_path for e in result.entries] == ["local.pdf"]
    cloud_id = db.get_file_by_path(conn, "cloud.pdf")["id"]
    assert all(int(r["key"].split("|")[0]) != cloud_id for r in records(conn))
    assert "cloud-only, left unopened: 1" in retitle.format_summary(result)
    # The same holds in a dry run.
    dry = run_retitle(conn, root, search, dry_run=True)
    assert dry.cloud_only == ["cloud.pdf"] and reads == ["local.pdf"]


@pytest.mark.parametrize("bits", [0x400000, 0x1000, 0x40000])
def test_all_cloud_only_attribute_bits_are_honoured(conn, root, monkeypatch, bits) -> None:
    add(conn, root, "cloud.pdf")
    mark_cloud_only(monkeypatch, root, {"cloud.pdf"}, bits)
    monkeypatch.setattr(retitle, "extract_pdf", lambda p: pytest.fail(f"opened {p}"))
    result = run_retitle(conn, root, FakeCrossref({"*": [hit()]}))
    assert result.cloud_only == ["cloud.pdf"] and result.entries == []


def test_cloud_only_file_is_picked_up_once_local(conn, root, monkeypatch) -> None:
    add(conn, root, "a.pdf")
    with monkeypatch.context() as m:
        mark_cloud_only(m, root, {"a.pdf"})
        assert run_retitle(conn, root, FakeCrossref({"*": [hit()]})).cloud_only == ["a.pdf"]
    result = run_retitle(conn, root, FakeCrossref({"*": [hit()]}))
    assert [e.outcome for e in result.entries] == [retitle.OUTCOME_MATCHED]


def test_file_changed_since_the_scan_is_left_alone(conn, root, monkeypatch) -> None:
    rel = add(conn, root, "a.pdf")
    path = root / rel
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 7_000_000_000))
    monkeypatch.setattr(retitle, "extract_pdf", lambda p: pytest.fail(f"opened {p}"))
    result = run_retitle(conn, root, FakeCrossref({"*": [hit()]}))
    assert result.stale == [rel] and result.entries == [] and records(conn) == []
    assert "changed since scan, run scan first: 1" in retitle.format_summary(result)


def test_onedrive_whole_second_mtime_is_not_a_change(conn, root) -> None:
    """OneDrive cuts a moved placeholder's mtime to whole seconds; still the same file."""
    rel = add(conn, root, "a.pdf")
    with conn:
        conn.execute("UPDATE files SET mtime_ns = ?", (1792101946417772600,))
    os.utime(root / rel, ns=(1792101946000000000, 1792101946000000000))
    result = run_retitle(conn, root, FakeCrossref({"*": [hit()]}))
    assert result.stale == [] and item_of(conn, rel)["status"] == "matched"


def test_missing_file_is_reported_not_recorded(conn, root) -> None:
    rel = add(conn, root, "a.pdf")
    (root / rel).unlink()
    result = run_retitle(conn, root, FakeCrossref({"*": [hit()]}))
    assert result.missing == [rel] and result.entries == [] and records(conn) == []
    assert item_of(conn, rel)["status"] == "needs_review"


def test_item_with_several_files_uses_its_first_usable_file(conn, root, monkeypatch) -> None:
    rel = add(conn, root, "a.pdf")
    # A second copy of the same paper, linked to the same item (as a duplicate merge would).
    make_pdf(root / "z_copy.pdf", [article_page()])
    scan.scan_folder(conn, root, "")
    item_id = db.get_file_by_path(conn, rel)["item_id"]
    with conn:
        db.update_file(conn, db.get_file_by_path(conn, "z_copy.pdf")["id"], item_id=item_id)
    mark_cloud_only(monkeypatch, root, {"a.pdf"})
    reads: list[str] = []
    real = retitle.extract_pdf
    monkeypatch.setattr(retitle, "extract_pdf", lambda p: reads.append(Path(p).name) or real(p))
    search = FakeCrossref({})

    result = run_retitle(conn, root, search)
    assert reads == ["z_copy.pdf"] and result.cloud_only == []  # first file blocked, second read
    assert len(result.entries) == 1 and result.entries[0].rel_path == "z_copy.pdf"

    again = run_retitle(conn, root, search)  # one attempt per item, not per file
    assert again.skipped_tried == 1 and reads == ["z_copy.pdf"]


def test_item_whose_files_are_all_unusable_reports_each_file(conn, root, monkeypatch) -> None:
    rel = add(conn, root, "a.pdf")
    make_pdf(root / "b.pdf", [article_page()])
    scan.scan_folder(conn, root, "")
    item_id = db.get_file_by_path(conn, rel)["item_id"]
    with conn:
        db.update_file(conn, db.get_file_by_path(conn, "b.pdf")["id"], item_id=item_id)
    (root / "b.pdf").unlink()
    mark_cloud_only(monkeypatch, root, {"a.pdf"})
    result = run_retitle(conn, root, FakeCrossref({"*": [hit()]}))
    assert result.cloud_only == ["a.pdf"] and result.missing == ["b.pdf"]
    assert result.entries == [] and records(conn) == []


def test_item_without_a_file_is_reported(conn, root) -> None:
    item_id = db.insert_item(conn, title="Orphan", status="needs_review")
    result = run_retitle(conn, root, FakeCrossref({"*": [hit()]}))
    assert result.no_file == [item_id] and result.entries == []
    assert "item without a file: 1" in retitle.format_summary(result)


# --- limit ----------------------------------------------------------------------------------


def test_limit_is_honoured_and_the_rest_waits_for_the_next_run(conn, root) -> None:
    for n in range(4):
        add(conn, root, f"p{n}.pdf", title=f"Distinct Title Number {n} About Polymers")
    search = FakeCrossref({})

    first = run_retitle(conn, root, search, limit=2)
    assert len(first.entries) == 2 and len(search.searches) == 2

    second = run_retitle(conn, root, search, limit=2)  # the two tried ones do not count
    assert len(second.entries) == 2 and second.skipped_tried == 2
    assert {e.rel_path for e in first.entries}.isdisjoint(e.rel_path for e in second.entries)

    third = run_retitle(conn, root, search, limit=2)
    assert third.entries == [] and third.skipped_tried == 4 and len(search.searches) == 4


def test_dry_run_honours_limit_too(conn, root) -> None:
    for n in range(3):
        add(conn, root, f"p{n}.pdf", title=f"Distinct Title Number {n} About Polymers")
    search = FakeCrossref({})
    assert len(run_retitle(conn, root, search, limit=1, dry_run=True).entries) == 1


# --- command line ----------------------------------------------------------------------------


def _cli_env(tmp_path: Path, monkeypatch, hits: dict[str, list[dict[str, Any]]]) -> tuple[Path, Path]:
    root = tmp_path / "OneDrive"
    db_path = tmp_path / "refdiver.db"
    connection = db.open_db(db_path)
    add(connection, root, "a.pdf")
    connection.close()
    config = SimpleNamespace(db_path=db_path, onedrive_root=root, mailto="me@example.org")
    monkeypatch.setattr(retitle, "load_config", lambda path: config)

    class Client(FakeCrossref):
        def __init__(self, conn, mailto) -> None:
            super().__init__(hits)

        def __enter__(self):
            return self

        def __exit__(self, *exc) -> None:
            return None

    monkeypatch.setattr(retitle, "CrossrefClient", Client)
    return root, db_path


def test_cli_parser_knows_retitle() -> None:
    args = cli.build_parser().parse_args(["retitle", "--dry-run", "--limit", "5"])
    assert (args.command, args.dry_run, args.limit) == ("retitle", True, 5)


def test_cli_dry_run_prints_the_proposal_and_changes_nothing(tmp_path, monkeypatch, capsys) -> None:
    _, db_path = _cli_env(tmp_path, monkeypatch, {"*": [hit()]})
    assert cli.main(["retitle", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "a.pdf" in out and "MATCH (would apply)" in out and DOI_T in out
    assert "matched:        1   (would be set to matched)" in out
    check = db.open_db(db_path)
    try:
        assert item_of(check, "a.pdf")["status"] == "needs_review"
        assert records(check) == []
    finally:
        check.close()


def test_cli_applies_and_a_rerun_skips(tmp_path, monkeypatch, capsys) -> None:
    _, db_path = _cli_env(tmp_path, monkeypatch, {})
    assert cli.main(["retitle", "--limit", "5"]) == 0
    assert "nothing found" in capsys.readouterr().out
    assert cli.main(["retitle"]) == 0
    assert "skipped, already tried: 1" in capsys.readouterr().out


def test_cli_rejects_bad_limit(capsys) -> None:
    assert cli.cmd_retitle(argparse.Namespace(limit=0, dry_run=False, config=None)) == 2
    assert "--limit" in capsys.readouterr().err


def test_cli_output_survives_a_console_codepage_without_the_characters(
    tmp_path, monkeypatch
) -> None:
    """As b8826bf: Greek letters in a Crossref title must not crash a cp1252 console."""
    greek = hit(title=TITLE + " ω–β phase", type="book")
    _cli_env(tmp_path, monkeypatch, {"*": [greek]})
    buffer = io.BytesIO()
    console = io.TextIOWrapper(buffer, encoding="cp1252", errors="strict", write_through=True)
    monkeypatch.setattr(sys, "stdout", console)

    assert cli.main(["retitle", "--dry-run"]) == 0

    out = buffer.getvalue().decode("cp1252")
    assert "phase" in out and "SUGGESTION" in out
