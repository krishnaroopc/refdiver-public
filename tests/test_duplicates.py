"""Tests for refdiver.duplicates and its web routes (temp dirs only, never real OneDrive).

The Recycle Bin is faked for every test (``fake_recycle_bin`` in conftest.py).
"""

from __future__ import annotations

import builtins
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from refdiver import db, duplicates, recycle, rename, scan
from refdiver.duplicates import DuplicateError, Selection
from refdiver.web import create_app

BASE = "http://127.0.0.1:8765"
GOOD = {"Origin": BASE}
TITLE = "Magnetic order in frustrated kagome lattices"


# --- helpers ------------------------------------------------------------------


class Library:
    """A temp OneDrive root plus a local DB (outside the root)."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.root = tmp_path / "OneDrive"
        (self.root / "Papers").mkdir(parents=True)
        self.db_path = tmp_path / "lib.sqlite"
        self.conn = db.open_db(self.db_path)
        duplicates.ensure_schema(self.conn)

    def add(
        self,
        name: str,
        *,
        title: str | None = TITLE,
        year: int | None = 2020,
        doi: str | None = None,
        authors=(("Smith", "Jane"),),
        status: str = "matched",
        folder: str = "Papers",
        data: bytes | None = None,
        content_hash: str | None = None,
        item_id: int | None = None,
        with_item: bool = True,
    ) -> int:
        """Create the PDF and its file row (and an item unless given/disabled)."""
        rel = f"{folder}/{name}" if folder else name
        path = db.from_rel_path(rel, self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if data is not None else f"%PDF {name}".encode())
        st = path.stat()
        with self.conn:
            if item_id is None and with_item:
                item_id = db.insert_item(
                    self.conn, title=title, year=year, doi=doi, status=status,
                    authors=list(authors),
                )
            return db.insert_file(
                self.conn, rel_path=rel, size=st.st_size, mtime_ns=st.st_mtime_ns,
                item_id=item_id, folder_id=db.get_or_create_folder(self.conn, folder),
                content_hash=content_hash,
            )

    def item_of(self, file_id: int) -> int | None:
        row = self.conn.execute("SELECT item_id FROM files WHERE id = ?", (file_id,)).fetchone()
        return row[0] if row else None

    def status(self, item_id: int) -> str:
        return self.conn.execute("SELECT status FROM items WHERE id = ?", (item_id,)).fetchone()[0]

    def rels(self) -> set[str]:
        return {r[0] for r in self.conn.execute("SELECT rel_path FROM files")}

    def disk(self) -> set[str]:
        return {p.relative_to(self.root).as_posix() for p in self.root.rglob("*") if p.is_file()}

    def states(self, batch_id: int) -> list[str]:
        return [r[0] for r in self.conn.execute(
            "SELECT state FROM dup_ops WHERE batch_id = ? ORDER BY seq", (batch_id,))]

    def cluster_of(self, file_id: int) -> duplicates.Cluster:
        return next(c for c in duplicates.find_clusters(self.conn) if file_id in c.file_ids)


@pytest.fixture
def lib(tmp_path: Path):
    library = Library(tmp_path)
    yield library
    library.conn.close()


class OpenGuard:
    """Fails on any Python-level open of a forbidden file name."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, forbidden: set[str]) -> None:
        real_open, real_os_open = builtins.open, os.open

        def check(file) -> None:
            if not isinstance(file, int) and os.path.basename(os.fspath(file)) in forbidden:
                raise AssertionError(f"file was opened: {file}")

        def guarded_open(file, *a, **kw):
            check(file)
            return real_open(file, *a, **kw)

        def guarded_os_open(path, *a, **kw):
            check(path)
            return real_os_open(path, *a, **kw)

        monkeypatch.setattr(builtins, "open", guarded_open)
        monkeypatch.setattr(os, "open", guarded_os_open)


def _snapshot(lib: Library) -> tuple:
    disk = sorted(
        (str(p.relative_to(lib.root)), p.stat().st_size, p.stat().st_mtime_ns)
        for p in lib.root.rglob("*")
    )
    return disk, list(lib.conn.iterdump())


def _pair(lib: Library, **kw) -> tuple[int, int]:
    """Two copies of one paper linked by DOI."""
    a = lib.add("a.pdf", doi="10.1000/xyz", **kw)
    b = lib.add("b.pdf", doi="https://doi.org/10.1000/XYZ", **kw)
    return a, b


def _remove(lib: Library, keep: int, removes: list[int], **kw) -> rename.ApplyResult:
    plan = duplicates.plan_removal(lib.conn, lib.root, [Selection(keep, removes)], **kw)
    return duplicates.apply_removal(lib.conn, lib.root, plan)


# --- normalisation ----------------------------------------------------------------


def test_normalize_title_strips_markup_accents_and_punctuation() -> None:
    assert duplicates.normalize_title("Über <i>Spin</i>-Glasses: a Review!") == (
        "uber spin glasses a review"
    )
    assert duplicates.normalize_title(None) == ""


def test_doi_key_variants() -> None:
    assert duplicates.doi_key("https://doi.org/10.1000/ABC") == "10.1000/abc"
    assert duplicates.doi_key("doi: 10.1000/abc") == "10.1000/abc"
    assert duplicates.doi_key("  ") is None


@pytest.mark.parametrize(
    "name, si",
    [
        ("ja123456_si_001.pdf", True), ("Smith_2020_SI.pdf", True), ("SI.pdf", True),
        ("nature12345-s1.pdf", True), ("12345_2020_MOESM1_ESM.pdf", True),
        ("supporting_information.pdf", True), ("Smith_2020.pdf", False),
        ("basis_sets.pdf", False), ("physics.pdf", False),
    ],
)
def test_si_file_names(name: str, si: bool) -> None:
    assert duplicates.looks_like_si_name(f"Papers/{name}") is si


# --- detection tiers ------------------------------------------------------------------


def test_doi_tier_high(lib: Library) -> None:
    a, b = _pair(lib, title=None)
    lib.add("other.pdf", doi="10.1000/other", title=None)
    [cluster] = duplicates.find_clusters(lib.conn)
    assert sorted(cluster.file_ids) == [a, b]
    assert cluster.confidence == "high" and cluster.tiers == ["doi"]


def test_title_year_tier_high(lib: Library) -> None:
    a = lib.add("a.pdf", title="Magnetic Order in <i>Frustrated</i> Kagome Lattices.")
    b = lib.add("b.pdf", title="magnetic order in frustrated kagome lattices")
    lib.add("c.pdf", title="Magnetic order in frustrated kagome lattices", year=2015)
    cluster = lib.cluster_of(a)  # c joins by a fuzzy link only (years differ)
    assert cluster.confidence_between(a, b) == "high"
    assert "title_year" in cluster.tiers
    c_id = next(f for f in cluster.file_ids if f not in (a, b))
    assert cluster.confidence_between(a, c_id) == "low"  # same title, years differ


def test_short_titles_are_not_compared(lib: Library) -> None:
    lib.add("a.pdf", title="Editorial")
    lib.add("b.pdf", title="Editorial")
    lib.add("c.pdf", title="A reply")
    lib.add("d.pdf", title="A reply")
    assert duplicates.find_clusters(lib.conn) == []


def test_same_title_different_dois_is_low(lib: Library) -> None:
    a = lib.add("a.pdf", doi="10.1000/one")
    b = lib.add("b.pdf", doi="10.1000/two")
    cluster = lib.cluster_of(a)
    assert cluster.confidence_between(a, b) == "low"


def test_hash_tier_uses_stored_hashes_only(lib: Library, monkeypatch) -> None:
    monkeypatch.setattr(scan, "hash_file", lambda p: pytest.fail(f"hashed {p}"))
    a = lib.add("a.pdf", title="One title of some length here", content_hash="f" * 64)
    b = lib.add("b.pdf", title="A completely different title", content_hash="f" * 64)
    c = lib.add("c.pdf", with_item=False, content_hash="f" * 64)  # no item yet
    lib.add("d.pdf", title="Unrelated paper about other topics", content_hash=None)
    OpenGuard(monkeypatch, {"a.pdf", "b.pdf", "c.pdf", "d.pdf"})
    [cluster] = duplicates.find_clusters(lib.conn)
    assert sorted(cluster.file_ids) == [a, b, c]
    assert cluster.tiers == ["hash"] and cluster.confidence == "high"
    assert cluster.suggested_keep != c  # a file without an item is not kept by default


def test_fuzzy_tier_medium_and_threshold(lib: Library) -> None:
    a = lib.add("a.pdf", title="Magnetic order in frustrated kagome lattices")
    b = lib.add("b.pdf", title="Magnetic orders in frustrated kagome lattice")
    lib.add("c.pdf", title="Magnetic disorder in triangular lattices")  # too different
    [cluster] = duplicates.find_clusters(lib.conn)
    assert sorted(cluster.file_ids) == [a, b]
    assert cluster.tiers == ["fuzzy"] and cluster.confidence == "medium"
    assert "similar title" in cluster.edges[0].reason


def test_fuzzy_with_different_first_author_is_low(lib: Library) -> None:
    a = lib.add("a.pdf", title="Magnetic order in frustrated kagome lattices")
    b = lib.add("b.pdf", title="Magnetic orders in frustrated kagome lattice",
                authors=(("Jones", "A"),))
    assert lib.cluster_of(a).confidence_between(a, b) == "low"


def test_si_and_main_article_not_paired_by_fuzzy_alone(lib: Library) -> None:
    """An SI file whose title is near the main article's is a low-confidence match only."""
    main = lib.add("Smith_2020.pdf", title="Magnetic order in frustrated kagome lattices")
    si = lib.add("Smith_2020_SI.pdf", title="Magnetic orders in frustrated kagome lattice")
    cluster = lib.cluster_of(main)
    assert cluster.tiers == ["fuzzy"]
    assert cluster.confidence == "low" and cluster.confidence_between(main, si) == "low"
    assert "supporting information" in cluster.edges[0].reason
    # Not acted on without an explicit acknowledgement...
    with pytest.raises(DuplicateError, match="low-confidence"):
        duplicates.plan_removal(lib.conn, lib.root, [Selection(main, [si])])
    # ...and the page does not tick it by default.
    assert cluster.match_to_keep(si) == "low"
    plan = duplicates.plan_removal(lib.conn, lib.root, [Selection(main, [si], low_ok=True)])
    assert [e.action for e in plan.entries] == ["trash"]


def test_si_title_not_paired_with_main_article(lib: Library) -> None:
    lib.add("a.pdf", title="Magnetic order in frustrated kagome lattices")
    lib.add("b.pdf", title="Supporting information: Magnetic order in frustrated kagome lattices")
    assert duplicates.find_clusters(lib.conn) == []


def test_si_file_with_same_doi_is_low_but_copies_stay_high(lib: Library) -> None:
    a, b = _pair(lib)
    si = lib.add("a_SI.pdf", doi="10.1000/xyz")
    cluster = lib.cluster_of(a)
    assert sorted(cluster.file_ids) == sorted([a, b, si])
    assert cluster.confidence == "low"
    assert cluster.confidence_between(a, b) == "high"
    assert cluster.confidence_between(a, si) == "low"
    # The two real copies can be resolved without touching the SI file.
    result = _remove(lib, a, [b])
    assert len(result.done) == 1 and "Papers/a_SI.pdf" in lib.disk()


def test_files_of_the_same_item_cluster(lib: Library) -> None:
    a = lib.add("a.pdf", title=None, year=None)
    b = lib.add("b.pdf", item_id=lib.item_of(a))
    [cluster] = duplicates.find_clusters(lib.conn)
    assert cluster.tiers == ["same_item"]
    result = _remove(lib, a, [b])
    assert len(result.done) == 1
    assert lib.status(lib.item_of(a)) == "matched"  # item keeps a file: not marked


def test_fuzzy_scales_to_thousands(lib: Library) -> None:
    words = [f"w{i:04d}" for i in range(4000)]
    with lib.conn:
        for i in range(2000):
            title = " ".join(words[(i * 7 + k * 13) % 4000] for k in range(8))
            item = db.insert_item(lib.conn, title=f"study of {title}", year=2000 + i % 20)
            db.insert_file(lib.conn, rel_path=f"Papers/f{i}.pdf", size=1, mtime_ns=1,
                           item_id=item)
    start = time.perf_counter()
    duplicates.find_clusters(lib.conn)
    assert time.perf_counter() - start < 20


# --- dry run and keep-set validation ------------------------------------------------------


def test_dry_run_changes_nothing(lib: Library, fake_recycle_bin) -> None:
    a, b = _pair(lib)
    before = _snapshot(lib)
    plan = duplicates.plan_removal(lib.conn, lib.root, [Selection(a, [b])])
    assert [(e.rel_path, e.action) for e in plan.entries] == [("Papers/b.pdf", "trash")]
    assert plan.entries[0].marks_item
    assert _snapshot(lib) == before
    assert fake_recycle_bin.names() == []


def test_keep_set_validation(lib: Library) -> None:
    a, b = _pair(lib)
    c = lib.add("c.pdf", title="Another paper on spin ice dynamics", doi="10.1000/c")
    d = lib.add("d.pdf", title="Another paper on spin ice dynamics", doi="10.1000/c")
    lone = lib.add("lone.pdf", title="Nothing like the others at all here", doi="10.1000/z")
    plan = lambda sels, **kw: duplicates.plan_removal(lib.conn, lib.root, sels, **kw)
    with pytest.raises(DuplicateError, match="not in any duplicate cluster"):
        plan([Selection(lone, [a])])
    with pytest.raises(DuplicateError, match="cannot also be removed"):
        plan([Selection(a, [a, b])])
    with pytest.raises(DuplicateError, match="not in the same cluster"):
        plan([Selection(a, [c])])
    with pytest.raises(DuplicateError, match="selected twice"):
        plan([Selection(a, [b, b])])
    with pytest.raises(DuplicateError, match="selected twice"):
        plan([Selection(a, [b])], removes=[b])
    with pytest.raises(DuplicateError, match="selected twice"):
        plan([Selection(a, [b]), Selection(b, [a])])
    with pytest.raises(DuplicateError, match="Choose which copy to keep"):
        plan([Selection(a, [b])], removes=[d])
    with pytest.raises(DuplicateError, match="not in any duplicate cluster"):
        plan([Selection(a, [])], removes=[lone])
    with pytest.raises(DuplicateError) as exc:
        plan([Selection(a, [b], cid="0" * 12)])
    assert exc.value.status == 409
    with pytest.raises(DuplicateError, match="Unknown mode"):
        plan([Selection(a, [b])], mode="delete")
    # The kept file's own box among ``removes`` is ignored; an empty selection is no-op.
    ok = plan([Selection(a, [])], removes=[a, b])
    assert [e.file_id for e in ok.actions] == [b]
    assert plan([Selection(c, [])]).entries == []


def test_changed_cluster_only_matters_when_selected(lib: Library) -> None:
    a, b = _pair(lib)
    c = lib.add("c.pdf", title="Another paper on spin ice dynamics", doi="10.1000/c")
    d = lib.add("d.pdf", title="Another paper on spin ice dynamics", doi="10.1000/c")
    page_cid = lib.cluster_of(a).cid
    lib.add("a_copy.pdf", doi="10.1000/xyz")  # the watcher adds a third copy of a/b
    form = {f"keep_{page_cid}": [str(a)], f"keep_{lib.cluster_of(c).cid}": [str(c)],
            "remove": [str(d)]}
    selections, removes = duplicates.parse_selection(form)
    plan = duplicates.plan_removal(lib.conn, lib.root, selections, removes=removes)
    assert [e.file_id for e in plan.actions] == [d]
    # Selecting a file of the changed cluster is refused with 409.
    form["remove"].append(str(b))
    selections, removes = duplicates.parse_selection(form)
    with pytest.raises(DuplicateError) as exc:
        duplicates.plan_removal(lib.conn, lib.root, selections, removes=removes)
    assert exc.value.status == 409


def test_plan_token_does_not_depend_on_the_order_of_the_clusters(lib: Library) -> None:
    """Preview and apply send the same choices in another field order; the token must match."""
    a, b = _pair(lib)
    c = lib.add("c.pdf", title="Another paper on spin ice dynamics", doi="10.1000/c")
    d = lib.add("d.pdf", title="Another paper on spin ice dynamics", doi="10.1000/c")
    ca, cc = lib.cluster_of(a).cid, lib.cluster_of(c).cid

    def token(*keeps: tuple[str, int], removes: tuple[int, ...]) -> str:
        form = {f"keep_{cid}": [str(fid)] for cid, fid in keeps}
        form["remove"] = [str(r) for r in removes]
        selections, loose = duplicates.parse_selection(form)
        return duplicates.plan_removal(lib.conn, lib.root, selections, removes=loose).token

    first = token((ca, a), (cc, c), removes=(b, d))
    assert token((cc, c), (ca, a), removes=(d, b)) == first
    assert token((ca, a), (cc, c), removes=(b,)) != first  # a different plan, a different token


def test_plan_skips_file_whose_size_or_mtime_differs(lib: Library) -> None:
    a, b = _pair(lib)
    (lib.root / "Papers" / "b.pdf").write_bytes(b"%PDF changed content")
    [entry] = duplicates.plan_removal(lib.conn, lib.root, [Selection(a, [b])]).entries
    assert entry.action == "skip" and "rescan first" in entry.reason


def test_plan_skips_cluster_when_kept_file_is_missing_or_changed(lib: Library) -> None:
    a, b = _pair(lib)
    (lib.root / "Papers" / "a.pdf").unlink()
    [entry] = duplicates.plan_removal(lib.conn, lib.root, [Selection(a, [b])]).entries
    assert entry.action == "skip" and "kept file" in entry.reason


# --- apply ---------------------------------------------------------------------------------


def test_apply_recycles_and_marks(lib: Library, fake_recycle_bin) -> None:
    a, b = _pair(lib)
    item_b = lib.item_of(b)
    result = _remove(lib, a, [b])
    assert result.done == [("Papers/b.pdf", "Recycle Bin")]
    assert lib.disk() == {"Papers/a.pdf"}
    assert fake_recycle_bin.names() == ["b.pdf"]
    assert lib.rels() == {"Papers/a.pdf"}
    assert lib.status(item_b) == "duplicate" and lib.status(lib.item_of(a)) == "matched"
    assert lib.states(result.batch_id) == ["done"]
    # A removal has no undo here: the file is in the Recycle Bin.
    with pytest.raises(DuplicateError, match="Recycle Bin"):
        duplicates.undo_batch(lib.conn, lib.root, result.batch_id)
    with pytest.raises(DuplicateError, match="Nothing to undo"):
        duplicates.undo_batch(lib.conn, lib.root)


def test_recycled_file_is_not_opened(lib: Library, monkeypatch, fake_recycle_bin) -> None:
    a, b = _pair(lib)
    OpenGuard(monkeypatch, {"a.pdf", "b.pdf"})
    _remove(lib, a, [b])
    assert fake_recycle_bin.names() == ["b.pdf"]


def test_recycled_file_leaves_rename_history_unlinked(lib: Library) -> None:
    a, b = _pair(lib)
    rename.ensure_schema(lib.conn)
    with lib.conn:
        lib.conn.execute("INSERT INTO rename_batches(kind) VALUES ('rename')")
        lib.conn.execute(
            "INSERT INTO rename_ops(batch_id, seq, file_id, old_rel_path, new_rel_path, state) "
            "VALUES (1, 0, ?, 'Papers/x.pdf', 'Papers/b.pdf', 'done')", (b,))
    _remove(lib, a, [b])
    assert lib.conn.execute("SELECT file_id FROM rename_ops").fetchone()[0] is None


def test_file_changed_between_plan_and_apply_is_not_recycled(
    lib: Library, fake_recycle_bin
) -> None:
    a, b = _pair(lib)
    plan = duplicates.plan_removal(lib.conn, lib.root, [Selection(a, [b])])
    path = lib.root / "Papers" / "b.pdf"
    path.write_bytes(b"%PDF edited by the user since")
    result = duplicates.apply_removal(lib.conn, lib.root, plan)
    assert result.done == [] and "rescan first" in result.failed[0][2]
    assert path.read_bytes() == b"%PDF edited by the user since"
    assert lib.rels() == {"Papers/a.pdf", "Papers/b.pdf"}
    assert fake_recycle_bin.calls == []


def test_source_vanished_between_plan_and_apply(lib: Library) -> None:
    a, b = _pair(lib)
    c = lib.add("c.pdf", doi="10.1000/xyz")
    plan = duplicates.plan_removal(lib.conn, lib.root, [Selection(a, [b, c])])
    (lib.root / "Papers" / "b.pdf").unlink()
    result = duplicates.apply_removal(lib.conn, lib.root, plan)
    assert [f[0] for f in result.failed] == ["Papers/b.pdf"]
    assert "not found on disk" in result.failed[0][2]
    assert result.done == [("Papers/c.pdf", "Recycle Bin")]
    assert "Papers/b.pdf" in lib.rels()  # row kept: only a rescan may drop it


def test_recycle_failure_keeps_file_and_row(lib: Library, fake_recycle_bin) -> None:
    a, b = _pair(lib)
    fake_recycle_bin.fail_with = recycle.TrashError("the Recycle Bin refused the file")
    result = _remove(lib, a, [b])
    assert result.done == [] and "refused" in result.failed[0][2]
    assert lib.disk() == {"Papers/a.pdf", "Papers/b.pdf"}
    assert lib.rels() == {"Papers/a.pdf", "Papers/b.pdf"}
    assert lib.status(lib.item_of(b)) == "matched"
    assert lib.states(result.batch_id) == ["failed"]


def test_kept_file_gone_at_apply_time_blocks_removal(lib: Library) -> None:
    a, b = _pair(lib)
    plan = duplicates.plan_removal(lib.conn, lib.root, [Selection(a, [b])])
    (lib.root / "Papers" / "a.pdf").unlink()
    result = duplicates.apply_removal(lib.conn, lib.root, plan)
    assert result.done == [] and "kept file" in result.failed[0][2]
    assert (lib.root / "Papers" / "b.pdf").exists()


def test_crossed_keepers_never_remove_the_last_copy(lib: Library) -> None:
    """Two previews with opposite keepers: the second cannot remove the remaining copy."""
    a, b = _pair(lib)
    plan1 = duplicates.plan_removal(lib.conn, lib.root, [Selection(a, [b])])
    plan2 = duplicates.plan_removal(lib.conn, lib.root, [Selection(b, [a])])
    duplicates.apply_removal(lib.conn, lib.root, plan1)
    result = duplicates.apply_removal(lib.conn, lib.root, plan2)
    assert result.done == [] and "kept file is no longer in the library" in result.failed[0][2]
    assert lib.disk() == {"Papers/a.pdf"}
    assert lib.rels() == {"Papers/a.pdf"}


def test_undo_log_must_not_live_in_onedrive(tmp_path: Path) -> None:
    root = tmp_path / "OneDrive"
    (root / "Papers").mkdir(parents=True)
    conn = db.open_db(root / "lib.sqlite")
    try:
        plan = duplicates.RemovalPlan("remove")
        with pytest.raises(rename.RenameError, match="must be local"):
            duplicates.apply_removal(conn, root, plan)
    finally:
        conn.close()


# --- crashes and recovery ------------------------------------------------------------------


def _three(lib: Library) -> tuple[int, int, int, int]:
    a, b = _pair(lib)
    c = lib.add("c.pdf", doi="10.1000/xyz")
    d = lib.add("d.pdf", doi="10.1000/xyz")
    return a, b, c, d


def test_crash_mid_batch_is_recovered(lib: Library, fake_recycle_bin, monkeypatch) -> None:
    a, b, c, d = _three(lib)
    plan = duplicates.plan_removal(lib.conn, lib.root, [Selection(a, [b, c, d])])
    real_finish = duplicates._finish_move
    calls = []

    def crash(conn, op):
        calls.append(op["rel_path"])
        if len(calls) == 2:
            raise KeyboardInterrupt("power cut after the file was recycled")
        real_finish(conn, op)

    monkeypatch.setattr(duplicates, "_finish_move", crash)
    with pytest.raises(KeyboardInterrupt):
        duplicates.apply_removal(lib.conn, lib.root, plan)
    monkeypatch.setattr(duplicates, "_finish_move", real_finish)
    batch = duplicates.list_batches(lib.conn)[0]["id"]
    assert lib.states(batch) == ["done", "pending", "pending"]
    assert not lib.conn.in_transaction
    # c is in the Recycle Bin, but its row is still there (rolled back).
    assert fake_recycle_bin.names() == ["b.pdf", "c.pdf"] and "Papers/c.pdf" in lib.rels()

    msgs = duplicates.recover_interrupted(lib.conn, lib.root)
    assert any("completed interrupted move Papers/c.pdf" in m for m in msgs)
    assert lib.states(batch) == ["done", "done", "failed"]
    assert lib.rels() == {"Papers/a.pdf", "Papers/d.pdf"}
    assert lib.status(lib.item_of(a)) == "matched"


def test_crash_before_disk_move_marks_op_failed(lib: Library, monkeypatch) -> None:
    a, b = _pair(lib)
    plan = duplicates.plan_removal(lib.conn, lib.root, [Selection(a, [b])])
    monkeypatch.setattr(duplicates, "_move_precheck",
                        lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        duplicates.apply_removal(lib.conn, lib.root, plan)
    monkeypatch.undo()
    msgs = duplicates.recover_interrupted(lib.conn, lib.root)
    assert msgs == ["interrupted, not done: move Papers/b.pdf"]
    assert lib.disk() == {"Papers/a.pdf", "Papers/b.pdf"}


def test_concurrent_recovery_leaves_a_running_batch_alone(lib: Library, monkeypatch) -> None:
    """Recovery from another connection mid-batch must not fail the batch's ops.

    Previously the second connection marked the not-yet-run ops ``failed``
    ("interrupted before the move"), so the batch stopped half-way.
    """
    a, b, c, d = _three(lib)
    plan = duplicates.plan_removal(lib.conn, lib.root, [Selection(a, [b, c, d])])
    other = db.connect(lib.db_path)
    real_run = duplicates._run_op
    seen: list[int] = []
    msgs: list[str] = []

    def run(conn, root, op_id, listings):
        seen.append(op_id)
        if len(seen) == 2:
            msgs.extend(duplicates.recover_interrupted(other, lib.root))
        return real_run(conn, root, op_id, listings)

    monkeypatch.setattr(duplicates, "_run_op", run)
    try:
        result = duplicates.apply_removal(lib.conn, lib.root, plan)
    finally:
        other.close()
    assert msgs == []
    assert len(result.done) == 3 and result.failed == []
    assert lib.states(result.batch_id) == ["done", "done", "done"]
    assert lib.disk() == {"Papers/a.pdf"}
    assert lib.rels() == {"Papers/a.pdf"}


# --- undo (marks only) -------------------------------------------------------------------------


def test_undo_leaves_status_the_user_changed(lib: Library) -> None:
    a, b = _pair(lib)
    item_b = lib.item_of(b)
    _remove(lib, a, [b], mode="mark")
    with lib.conn:
        db.update_item(lib.conn, item_b, status="needs_review")
    undo = duplicates.undo_batch(lib.conn, lib.root)
    assert undo.done == [] and "status changed" in undo.failed[0][2]
    assert lib.status(item_b) == "needs_review"


# --- mark mode ---------------------------------------------------------------------------------


def test_mark_mode_changes_status_only_and_undoes(lib: Library) -> None:
    a, b = _pair(lib)
    before_disk = lib.disk()
    result = _remove(lib, a, [b], mode="mark")
    assert len(result.done) == 1 and lib.disk() == before_disk
    assert lib.status(lib.item_of(b)) == "duplicate"
    assert lib.status(lib.item_of(a)) == "matched"
    assert lib.rels() == {"Papers/a.pdf", "Papers/b.pdf"}
    duplicates.undo_batch(lib.conn, lib.root)
    assert lib.status(lib.item_of(b)) == "matched"


def test_mark_mode_skips_kept_item_and_fileless_rows(lib: Library) -> None:
    a = lib.add("a.pdf", content_hash="e" * 64)
    b = lib.add("b.pdf", item_id=lib.item_of(a), content_hash="e" * 64)
    c = lib.add("c.pdf", with_item=False, content_hash="e" * 64)
    plan = duplicates.plan_removal(lib.conn, lib.root, [Selection(a, [b, c])], mode="mark")
    assert [(e.action, e.reason) for e in plan.entries] == [
        ("skip", "same item as the kept file"), ("skip", "file has no library item")]


# --- old quarantine folder, cloud-only files ----------------------------------------------------


def test_scan_still_skips_a_leftover_quarantine_folder(lib: Library) -> None:
    """Files an old version moved to .refdiver-trash are not picked up again."""
    old = lib.root / ".refdiver-trash" / "Papers" / "old.pdf"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"%PDF old")
    res = scan.scan_folder(lib.conn, lib.root, "")
    assert res.added == [] and ".refdiver-trash" not in res.folders
    res = scan.scan_folder(lib.conn, lib.root, ".refdiver-trash/Papers")
    assert res.added == [] and res.folders == []


@pytest.mark.skipif(sys.platform != "win32", reason="needs Windows file attributes")
def test_cloud_only_file_is_recycled_without_opening(
    lib: Library, monkeypatch, fake_recycle_bin
) -> None:
    """A real FILE_ATTRIBUTE_OFFLINE file: removed by name only, never opened or hashed."""
    import ctypes

    k32 = ctypes.windll.kernel32
    a = lib.add("a.pdf", content_hash="c" * 64)
    b = lib.add("cloud.pdf", title="Different title, same bytes as a", content_hash="c" * 64)
    path = lib.root / "Papers" / "cloud.pdf"
    attrs = k32.GetFileAttributesW(str(path))
    assert k32.SetFileAttributesW(str(path), attrs | scan.FILE_ATTRIBUTE_OFFLINE)
    try:
        assert scan.file_attributes(path.stat()) & scan.FILE_ATTRIBUTE_OFFLINE
        with lib.conn:
            db.update_file(lib.conn, b, cloud_only=True)
        OpenGuard(monkeypatch, {"a.pdf", "cloud.pdf"})
        monkeypatch.setattr(scan, "hash_file", lambda p: pytest.fail(f"hashed {p}"))

        [cluster] = duplicates.find_clusters(lib.conn)
        assert cluster.tiers == ["hash"] and cluster.suggested_keep == a

        plan = duplicates.plan_removal(lib.conn, lib.root, [Selection(a, [b])])
        assert plan.entries[0].action == "trash" and plan.entries[0].cloud_only
        result = duplicates.apply_removal(lib.conn, lib.root, plan)
        assert result.done == [("Papers/cloud.pdf", "Recycle Bin")]
        assert fake_recycle_bin.names() == ["cloud.pdf"]
    finally:
        for p in [path, *fake_recycle_bin.folder.iterdir()]:
            if p.exists():
                k32.SetFileAttributesW(str(p), attrs)


# --- very different sizes -------------------------------------------------------------------


def test_same_doi_but_very_different_sizes_is_low(lib: Library) -> None:
    """A supporting-information file shares the article's DOI but is a different document."""
    a = lib.add("paper.pdf", doi="10.1000/xyz", data=b"%PDF" + b"x" * 1_000_000)
    b = lib.add("paper (2).pdf", doi="10.1000/xyz", data=b"%PDF" + b"y" * 100_000)
    cluster = lib.cluster_of(a)
    assert cluster.confidence == "low" and cluster.confidence_between(a, b) == "low"
    assert any("file sizes differ a lot" in e.reason for e in cluster.edges)
    with pytest.raises(DuplicateError, match="low-confidence"):
        duplicates.plan_removal(lib.conn, lib.root, [Selection(a, [b])])
    ok = duplicates.plan_removal(lib.conn, lib.root, [Selection(a, [b], low_ok=True)])
    assert [e.action for e in ok.entries] == ["trash"]


def test_same_item_but_very_different_sizes_is_low(lib: Library) -> None:
    a = lib.add("paper.pdf", data=b"%PDF" + b"x" * 500_000)
    b = lib.add("paper (2).pdf", item_id=lib.item_of(a), data=b"%PDF" + b"y" * 20_000)
    cluster = lib.cluster_of(a)
    assert cluster.tiers == ["same_item"] and cluster.confidence == "low"


def test_same_doi_with_similar_sizes_stays_high(lib: Library) -> None:
    a = lib.add("paper.pdf", doi="10.1000/xyz", data=b"%PDF" + b"x" * 300_000)
    b = lib.add("paper (2).pdf", doi="10.1000/xyz", data=b"%PDF" + b"y" * 250_000)
    assert lib.cluster_of(a).confidence == "high"


def test_identical_content_is_never_downgraded_by_size() -> None:
    big = duplicates.Member(1, "a.pdf", 5_000_000, 0, "h" * 64, False, None)
    small = duplicates.Member(2, "b.pdf", 10, 0, "h" * 64, False, None)
    edges = [duplicates.Edge(1, 2, duplicates.TIER_HASH, duplicates.HIGH, "identical")]
    assert duplicates._downgrade_by_size(edges, {1: big, 2: small}) == edges
    doi = [duplicates.Edge(1, 2, duplicates.TIER_DOI, duplicates.HIGH, "same DOI")]
    [low] = duplicates._downgrade_by_size(doi, {1: big, 2: small})
    assert low.confidence == duplicates.LOW and "4.8 MB vs 10 B" in low.reason


# --- web --------------------------------------------------------------------------------------


@pytest.fixture
def web(lib: Library):
    client = TestClient(create_app(lib.db_path, lib.root), base_url=BASE)
    return client, lib


def _form_for(html: str) -> list[tuple[str, str]]:
    """The checked/selected defaults of the duplicates form."""
    fields = []
    for m in re.finditer(r'<input type="radio" name="(keep_\w+)" value="(\d+)"\s+checked', html):
        fields.append((m.group(1), m.group(2)))
    for m in re.finditer(r'<input type="checkbox" name="remove" value="(\d+)"\s+checked', html):
        fields.append(("remove", m.group(1)))
    return fields


def _data(fields: list[tuple[str, str]]) -> dict[str, list[str]]:
    """Form fields as httpx wants repeated names: a dict of lists."""
    out: dict[str, list[str]] = {}
    for k, v in fields:
        out.setdefault(k, []).append(v)
    return out


def _token(html: str) -> str:
    return re.search(r'name="token" value="([0-9a-f]+)"', html).group(1)


def test_page_shows_clusters_side_by_side_escaped(web) -> None:
    client, lib = web
    a = lib.add("a.pdf", title="<script>alert(1)</script> magnetic kagome order", doi="10.1000/q")
    lib.add("b.pdf", title="<script>alert(1)</script> magnetic kagome order", doi="10.1000/q")
    resp = client.get("/duplicates")
    assert resp.status_code == 200
    assert "<script>alert(1)</script>" not in resp.text and "&lt;script&gt;" in resp.text
    assert "Papers/a.pdf" in resp.text and "Papers/b.pdf" in resp.text
    assert "high confidence" in resp.text and "same DOI" in resp.text
    assert ("keep_" + lib.cluster_of(a).cid) in resp.text


def test_page_needs_root(lib: Library) -> None:
    client = TestClient(create_app(lib.db_path), base_url=BASE)
    assert client.get("/duplicates").status_code == 503
    assert client.post("/duplicates/preview", data={}, headers=GOOD).status_code == 503


@pytest.mark.parametrize("headers", [{}, {"Origin": "http://attacker.example"},
                                     {"Origin": BASE, "Sec-Fetch-Site": "cross-site"}])
def test_posts_without_same_origin_rejected(web, headers) -> None:
    client, lib = web
    a, b = _pair(lib)
    cid = lib.cluster_of(a).cid
    data = {f"keep_{cid}": str(a), "remove": str(b), "confirm": "yes", "token": "x"}
    for path in ("/duplicates/preview", "/duplicates/apply", "/duplicates/undo"):
        assert client.post(path, data=data, headers=headers).status_code == 403
    assert lib.disk() == {"Papers/a.pdf", "Papers/b.pdf"}


def test_preview_apply_flow(web) -> None:
    client, lib = web
    a, b = _pair(lib)
    page = client.get("/duplicates").text
    fields = _form_for(page) + [("mode", "remove")]
    preview = client.post("/duplicates/preview", data=_data(fields), headers=GOOD)
    assert preview.status_code == 200 and "Recycle Bin" in preview.text
    assert lib.disk() == {"Papers/a.pdf", "Papers/b.pdf"}  # preview changes nothing
    token = _token(preview.text)

    no_confirm = client.post("/duplicates/apply", data=_data(fields + [("token", token)]), headers=GOOD)
    assert no_confirm.status_code == 400

    tampered = client.post("/duplicates/apply",
                           data=_data(fields + [("token", "0" * 32), ("confirm", "yes")]),
                           headers=GOOD)
    assert tampered.status_code == 409 and lib.disk() == {"Papers/a.pdf", "Papers/b.pdf"}

    # Same token, but the selection was edited (keep b instead of a): plan differs.
    swapped = [(k, str(b)) if k.startswith("keep_") else (k, v) for k, v in fields]
    swapped = [(k, str(a)) if k == "remove" else (k, v) for k, v in swapped]
    edited = client.post("/duplicates/apply",
                         data=_data(swapped + [("token", token), ("confirm", "yes")]),
                         headers=GOOD)
    assert edited.status_code == 409 and lib.disk() == {"Papers/a.pdf", "Papers/b.pdf"}

    ok = client.post("/duplicates/apply",
                     data=_data(fields + [("token", token), ("confirm", "yes")]), headers=GOOD)
    assert ok.status_code == 200, ok.text
    assert lib.disk() == {"Papers/a.pdf"}
    assert "Recycle Bin" in ok.text

    # Recycled files cannot be undone from here (restore them from the Recycle Bin).
    undo = client.post("/duplicates/undo", data={"confirm": "yes"}, headers=GOOD)
    assert undo.status_code == 400 and lib.disk() == {"Papers/a.pdf"}


def test_preview_rejects_bad_selection(web) -> None:
    client, lib = web
    a, b = _pair(lib)
    lone = lib.add("lone.pdf", title="Nothing like the others at all here", doi="10.1000/z")
    cid = lib.cluster_of(a).cid
    bad = client.post("/duplicates/preview",
                      data={f"keep_{cid}": str(a), "remove": str(lone)}, headers=GOOD)
    assert bad.status_code == 400
    stale = client.post("/duplicates/preview",
                        data={"keep_000000000000": str(a), "remove": str(b)}, headers=GOOD)
    assert stale.status_code == 409
    junk = client.post("/duplicates/preview",
                       data={f"keep_{cid}": "x", "remove": str(b)}, headers=GOOD)
    assert junk.status_code == 400


def test_low_confidence_needs_acknowledgement_in_the_ui(web) -> None:
    client, lib = web
    main = lib.add("Smith_2020.pdf", title="Magnetic order in frustrated kagome lattices")
    si = lib.add("Smith_2020_SI.pdf", title="Magnetic orders in frustrated kagome lattice")
    page = client.get("/duplicates").text
    assert ("remove", str(si)) not in _form_for(page)  # not ticked by default
    assert 'name="low_ok"' in page
    cid = lib.cluster_of(main).cid
    data = {f"keep_{cid}": str(main), "remove": str(si)}
    assert client.post("/duplicates/preview", data=data, headers=GOOD).status_code == 400
    ok = client.post("/duplicates/preview", data={**data, "low_ok": cid}, headers=GOOD)
    assert ok.status_code == 200


def test_db_error_is_not_swallowed(lib: Library) -> None:
    """A broken database surfaces as an error, it is not reported as 'no duplicates'."""
    lib.conn.execute("DROP TABLE files")
    with pytest.raises(sqlite3.OperationalError):
        duplicates.find_clusters(lib.conn)
