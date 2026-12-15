""" "not a duplicate" dismissals, the ``duplicates`` CLI, startup recovery,
and the BibTeX exclusion of duplicate items (temp dirs only)."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import bibtexparser
import pytest
from fastapi.testclient import TestClient

from refdiver import __main__ as cli
from refdiver import bibtex, db, duplicates, watcher, web
from refdiver.duplicates import DuplicateError, Selection
from refdiver.web import create_app
from tests.test_duplicates import BASE, GOOD, Library, _pair, _three


@pytest.fixture
def lib(tmp_path: Path):
    library = Library(tmp_path)
    yield library
    library.conn.close()


# --- dismissal: schema and function --------------------------------------------------------


def test_schema_has_dismissal_table_and_migrates_from_v6(tmp_path: Path) -> None:
    assert db.SCHEMA_VERSION >= 7
    path = tmp_path / "old.sqlite"
    conn = db.open_db(path)
    conn.executescript("DROP TABLE dup_dismissed; PRAGMA user_version = 6;")
    conn.close()
    for _ in range(2):  # the migration is idempotent
        conn = db.open_db(path)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        assert conn.execute("SELECT count(*) FROM dup_dismissed").fetchone()[0] == 0
        conn.close()


def test_dismiss_cluster_hides_it_and_touches_no_file(lib: Library) -> None:
    a, b = _pair(lib)
    disk, rels = lib.disk(), lib.rels()
    cluster = lib.cluster_of(a)
    assert duplicates.dismiss_cluster(lib.conn, cluster.cid) == 1
    assert duplicates.find_clusters(lib.conn) == []
    assert lib.disk() == disk and lib.rels() == rels
    assert {lib.status(lib.item_of(f)) for f in (a, b)} == {"matched"}
    # Removing the pair is no longer possible: it is not a cluster any more.
    with pytest.raises(DuplicateError):
        duplicates.plan_removal(lib.conn, lib.root, [Selection(a, [b])])


def test_dismiss_group_is_idempotent_and_leaves_other_clusters(lib: Library) -> None:
    a, b = _pair(lib)
    c = lib.add("c.pdf", title="Quantum spin liquids in organic salts", doi="10.2000/q")
    d = lib.add("d.pdf", title="Quantum spin liquids in organic salts", doi="10.2000/q")
    assert duplicates.dismiss_group(lib.conn, [a, b]) == 1
    assert duplicates.dismiss_group(lib.conn, [b, a]) == 0
    [cluster] = duplicates.find_clusters(lib.conn)
    assert sorted(cluster.file_ids) == [c, d]


def test_dismissing_a_whole_group_of_three_pairs(lib: Library) -> None:
    a, b, c, d = _three(lib)
    cluster = lib.cluster_of(a)
    n = len(cluster.file_ids)
    assert duplicates.dismiss_cluster(lib.conn, cluster.cid) == n * (n - 1) // 2
    assert all(a not in c2.file_ids for c2 in duplicates.find_clusters(lib.conn))


def test_dismissal_applies_to_the_hash_tier(lib: Library) -> None:
    data = b"%PDF identical bytes"
    a = lib.add("a.pdf", title="First unrelated paper about birds", year=2001,
                data=data, content_hash="ab" * 32)
    b = lib.add("b.pdf", title="Second different paper on fish", year=2002,
                data=data, content_hash="ab" * 32)
    [cluster] = duplicates.find_clusters(lib.conn)
    assert cluster.tiers == ["hash"]
    duplicates.dismiss_group(lib.conn, [a, b])
    assert duplicates.find_clusters(lib.conn) == []


def test_undismiss_brings_the_group_back(lib: Library) -> None:
    a, b = _pair(lib)
    duplicates.dismiss_group(lib.conn, [a, b])
    [(item_a, item_b)] = duplicates._item_pairs(lib.conn, [a, b])
    assert duplicates.undismiss_pair(lib.conn, item_a, item_b) == 1
    with pytest.raises(DuplicateError) as err:  # no longer dismissed
        duplicates.undismiss_pair(lib.conn, item_b, item_a)
    assert err.value.status == 409
    assert sorted(lib.cluster_of(a).file_ids) == [a, b]


def test_dismiss_needs_two_items(lib: Library) -> None:
    item = db.insert_item(lib.conn, title="Only one item here please", year=2020)
    lib.conn.commit()
    a = lib.add("a.pdf", item_id=item)
    b = lib.add("b.pdf", item_id=item)  # two files of one item
    c = lib.add("c.pdf", with_item=False)
    for ids in ([a, b], [a], [c, a], []):
        with pytest.raises(DuplicateError):
            duplicates.dismiss_group(lib.conn, ids)
    assert lib.conn.execute("SELECT count(*) FROM dup_dismissed").fetchone()[0] == 0


def test_unknown_cluster_id_is_a_409(lib: Library) -> None:
    _pair(lib)
    with pytest.raises(DuplicateError) as err:
        duplicates.dismiss_cluster(lib.conn, "nonexistent00")
    assert err.value.status == 409


def test_dismissal_goes_with_its_item(lib: Library) -> None:
    a, b = _pair(lib)
    item_a = lib.item_of(a)
    duplicates.dismiss_group(lib.conn, [a, b])
    with lib.conn:
        lib.conn.execute("DELETE FROM files WHERE id = ?", (a,))
        lib.conn.execute("DELETE FROM items WHERE id = ?", (item_a,))
    assert lib.conn.execute("SELECT count(*) FROM dup_dismissed").fetchone()[0] == 0


# --- dismissal: web ------------------------------------------------------------------------


@pytest.fixture
def web_client(lib: Library):
    return TestClient(create_app(lib.db_path, lib.root), base_url=BASE), lib


def test_web_page_offers_the_button_and_dismiss_works(web_client) -> None:
    client, lib = web_client
    a, b = _pair(lib)
    cid = lib.cluster_of(a).cid
    page = client.get("/duplicates").text
    assert 'formaction="/duplicates/dismiss"' in page and f'value="{cid}"' in page
    resp = client.post("/duplicates/dismiss", data={"dismiss": cid}, headers=GOOD)
    assert resp.status_code == 200 and "Marked as not duplicates" in resp.text
    assert "No duplicates found" in resp.text
    assert "No duplicates found" in client.get("/duplicates").text
    assert lib.disk() == {"Papers/a.pdf", "Papers/b.pdf"}
    assert lib.rels() == {"Papers/a.pdf", "Papers/b.pdf"}


def test_web_dismiss_errors(web_client) -> None:
    client, lib = web_client
    a, b = _pair(lib)
    assert client.post("/duplicates/dismiss", data={}, headers=GOOD).status_code == 400
    assert client.post("/duplicates/dismiss", data={"dismiss": "stale"},
                       headers=GOOD).status_code == 409
    assert lib.cluster_of(a)  # nothing was dismissed


@pytest.mark.parametrize("headers", [{}, {"Origin": "http://attacker.example"},
                                     {"Origin": BASE, "Sec-Fetch-Site": "cross-site"}])
def test_web_dismiss_needs_same_origin(web_client, headers) -> None:
    client, lib = web_client
    a, _b = _pair(lib)
    cid = lib.cluster_of(a).cid
    assert client.post("/duplicates/dismiss", data={"dismiss": cid},
                       headers=headers).status_code == 403
    assert lib.cluster_of(a)


def test_web_dismiss_needs_root(lib: Library) -> None:
    client = TestClient(create_app(lib.db_path), base_url=BASE)
    assert client.post("/duplicates/dismiss", data={"dismiss": "x"},
                       headers=GOOD).status_code == 503


def test_web_lists_dismissed_pairs_and_undismiss_brings_them_back(web_client) -> None:
    client, lib = web_client
    a, b = _pair(lib)
    cid = lib.cluster_of(a).cid
    client.post("/duplicates/dismiss", data={"dismiss": cid}, headers=GOOD)
    page = client.get("/duplicates").text
    pairs = duplicates.list_dismissed(lib.conn)
    assert len(pairs) == 1 and 'action="/duplicates/undismiss"' in page
    data = {"item_a": pairs[0]["a"]["id"], "item_b": pairs[0]["b"]["id"]}
    resp = client.post("/duplicates/undismiss", data=data, headers=GOOD)
    assert resp.status_code == 200 and "No longer marked" in resp.text
    assert duplicates.list_dismissed(lib.conn) == []
    assert lib.cluster_of(a)  # listed again
    assert lib.disk() == {"Papers/a.pdf", "Papers/b.pdf"}


def test_web_undismiss_errors_and_origin(web_client) -> None:
    client, lib = web_client
    _pair(lib)
    assert client.post("/duplicates/undismiss", data={}, headers=GOOD).status_code == 400
    assert client.post("/duplicates/undismiss", data={"item_a": "x", "item_b": "y"},
                       headers=GOOD).status_code == 400
    assert client.post("/duplicates/undismiss", data={"item_a": "1", "item_b": "2"},
                       headers=GOOD).status_code == 409
    assert client.post("/duplicates/undismiss", data={"item_a": "1", "item_b": "2"},
                       headers={"Origin": "http://attacker.example"}).status_code == 403


def test_web_undismiss_needs_root(lib: Library) -> None:
    client = TestClient(create_app(lib.db_path), base_url=BASE)
    assert client.post("/duplicates/undismiss", data={"item_a": "1", "item_b": "2"},
                       headers=GOOD).status_code == 503


# --- CLI -----------------------------------------------------------------------------------


@pytest.fixture
def cfg(lib: Library, tmp_path: Path) -> Path:
    path = tmp_path / "c.toml"
    path.write_text(
        f'onedrive_root = "{lib.root.as_posix()}"\nmailto = "a@b.c"\n'
        f'watched_folders = ["Papers"]\ndb_path = "{lib.db_path.as_posix()}"\n'
    )
    return path


def run(cfg: Path, *args: str) -> int:
    return cli.main(["duplicates", *args, "--config", str(cfg)])


def token_of(text: str) -> str:
    return text.rsplit("--token ", 1)[1].split()[0]


def test_cli_lists_groups(lib: Library, cfg: Path, capsys) -> None:
    a, b = _pair(lib)
    assert run(cfg) == 0
    out = capsys.readouterr().out
    assert lib.cluster_of(a).cid in out and "Papers/a.pdf" in out and "Papers/b.pdf" in out
    assert "(keep)" in out and "1 duplicate group(s)" in out


def test_cli_lists_nothing_when_clean(lib: Library, cfg: Path, capsys) -> None:
    assert run(cfg) == 0
    assert "No duplicates found." in capsys.readouterr().out


def test_cli_remove_previews_then_recycles_with_the_token(
    lib: Library, cfg: Path, capsys, monkeypatch
) -> None:
    a, b = _pair(lib)
    assert run(cfg, "--remove") == 0
    preview = capsys.readouterr().out
    assert "RECYCLE Papers/b.pdf" in preview and "Preview only" in preview
    assert lib.disk() == {"Papers/a.pdf", "Papers/b.pdf"}  # a preview changes nothing
    token = token_of(preview)

    def forbidden(*args, **kw):
        raise AssertionError("a file was deleted")

    monkeypatch.setattr(os, "remove", forbidden)
    monkeypatch.setattr(os, "unlink", forbidden)
    monkeypatch.setattr(Path, "unlink", forbidden)
    assert run(cfg, "--remove", "--token", token) == 0
    out = capsys.readouterr().out
    assert "1 recycled, 0 failed" in out
    assert lib.disk() == {"Papers/a.pdf"}
    assert lib.rels() == {"Papers/a.pdf"}
    assert lib.status(lib.item_of(a)) == "matched"
    assert duplicates.last_undoable_batch(lib.conn) is None  # in the Recycle Bin: no undo


def test_cli_stale_or_wrong_token_changes_nothing(lib: Library, cfg: Path, capsys) -> None:
    _pair(lib)
    assert run(cfg, "--remove") == 0
    token = token_of(capsys.readouterr().out)
    assert run(cfg, "--remove", "--token", "0" * 32) == 1
    assert "changed since that preview" in capsys.readouterr().err
    assert lib.disk() == {"Papers/a.pdf", "Papers/b.pdf"}
    # The library changes after the preview: the old token no longer applies.
    lib.add("c.pdf", doi="10.1000/xyz")
    assert run(cfg, "--remove", "--token", token) == 1
    assert lib.disk() >= {"Papers/a.pdf", "Papers/b.pdf", "Papers/c.pdf"}
    assert not any(p.startswith(".refdiver-trash") for p in lib.disk())


def test_cli_token_without_remove_and_unknown_group(lib: Library, cfg: Path, capsys) -> None:
    _pair(lib)
    assert run(cfg, "--token", "abc") == 2
    assert "--token needs --remove" in capsys.readouterr().err
    assert run(cfg, "--remove", "--cluster", "nonexistent00") == 2
    assert "No such duplicate group" in capsys.readouterr().err


def test_cli_cluster_filter(lib: Library, cfg: Path, capsys) -> None:
    _pair(lib)
    lib.add("d.pdf", title="Spin glass behaviour of amorphous alloys", year=1999,
            doi="10.5555/zzz")
    e = lib.add("e.pdf", title="Spin glass behaviour of amorphous alloys", year=1999,
                doi="10.5555/zzz")
    assert run(cfg, "--remove", "--cluster", lib.cluster_of(e).cid) == 0
    out = capsys.readouterr().out
    assert "RECYCLE Papers/e.pdf" in out and "Papers/b.pdf" not in out


def test_cli_medium_matches_need_min_confidence(lib: Library, cfg: Path, capsys) -> None:
    lib.add("a.pdf", title="Magnetic order in frustrated kagome lattices")
    lib.add("b.pdf", title="Magnetic orders in frustrated kagome lattice")
    assert run(cfg, "--remove") == 0
    assert "RECYCLE" not in capsys.readouterr().out
    assert run(cfg, "--remove", "--min-confidence", "medium") == 0
    assert "RECYCLE Papers/b.pdf" in capsys.readouterr().out


def test_cli_low_confidence_is_never_selected(lib: Library, cfg: Path, capsys) -> None:
    lib.add("main.pdf", title="Magnetic order in frustrated kagome lattices", doi="10.1000/m")
    lib.add("main_si.pdf", title="Magnetic order in frustrated kagome lattices", doi="10.1000/m")
    run(cfg, "--remove", "--min-confidence", "medium")
    assert "RECYCLE" not in capsys.readouterr().out


def test_cli_dismiss(lib: Library, cfg: Path, capsys) -> None:
    a, _b = _pair(lib)
    cid = lib.cluster_of(a).cid
    assert run(cfg, "--dismiss", cid) == 0
    assert "1 pair(s) marked as not duplicates" in capsys.readouterr().out
    assert run(cfg) == 0
    assert "No duplicates found." in capsys.readouterr().out
    assert run(cfg, "--dismiss", cid) == 2  # the group is gone now
    assert "changed or is gone" in capsys.readouterr().err
    assert lib.disk() == {"Papers/a.pdf", "Papers/b.pdf"}


def test_cli_needs_config(tmp_path: Path, capsys) -> None:
    assert cli.main(["duplicates", "--config", str(tmp_path / "nope.toml")]) == 2
    assert "Config file not found" in capsys.readouterr().err


# --- startup recovery ----------------------------------------------------------------------


def _interrupted_removal(lib: Library, monkeypatch) -> int:
    a, b = _pair(lib)
    plan = duplicates.plan_removal(lib.conn, lib.root, [Selection(a, [b])])
    monkeypatch.setattr(duplicates, "_finish_move",
                        lambda *a: (_ for _ in ()).throw(KeyboardInterrupt("power cut")))
    with pytest.raises(KeyboardInterrupt):
        duplicates.apply_removal(lib.conn, lib.root, plan)
    monkeypatch.undo()
    return b


def test_recover_on_startup_is_safe_when_nothing_is_pending(lib: Library) -> None:
    fresh = sqlite3.connect(":memory:")  # not even a duplicate log yet
    fresh.row_factory = sqlite3.Row
    messages: list[str] = []
    assert duplicates.recover_on_startup(fresh, lib.root, messages.append) == []
    assert duplicates.recover_on_startup(lib.conn, lib.root, messages.append) == []
    assert duplicates.recover_on_startup(lib.conn, None, messages.append) == []
    assert messages == []


def test_recover_on_startup_completes_an_interrupted_move(lib: Library, monkeypatch) -> None:
    _interrupted_removal(lib, monkeypatch)
    assert "Papers/b.pdf" in lib.rels()
    lines: list[str] = []
    messages = duplicates.recover_on_startup(lib.conn, lib.root, lines.append)
    assert any("completed interrupted move Papers/b.pdf" in m for m in messages)
    assert lines and lines[0].startswith("refdiver: duplicates: ")
    assert lib.rels() == {"Papers/a.pdf"}


def test_recover_on_startup_never_raises_for_a_database_error(lib: Library, monkeypatch) -> None:
    def boom(conn, root):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(duplicates, "recover_interrupted", boom)
    lines: list[str] = []
    assert duplicates.recover_on_startup(lib.conn, lib.root, lines.append) == []
    assert "database is locked" in lines[0]


def test_serve_recovers_before_starting(lib: Library, monkeypatch) -> None:
    import uvicorn

    _interrupted_removal(lib, monkeypatch)
    started: list[set[str]] = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: started.append(set(lib.rels())))
    web.serve(lib.db_path, onedrive_root=lib.root)
    assert started == [{"Papers/a.pdf"}]  # already recovered when the server started


def test_serve_without_root_just_starts(lib: Library, monkeypatch) -> None:
    import uvicorn

    called: list[int] = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: called.append(1))
    web.serve(lib.db_path)
    assert called == [1]


def test_watch_recovers_before_watching(lib: Library, cfg: Path, monkeypatch) -> None:
    _interrupted_removal(lib, monkeypatch)
    seen: list[set[str]] = []

    def fake_run(self, stop=None) -> None:
        seen.append(set(lib.rels()))
        raise KeyboardInterrupt

    monkeypatch.setattr(watcher.Watcher, "run", fake_run)
    assert cli.main(["watch", "--config", str(cfg), "--debounce", "1"]) == 0
    assert seen == [{"Papers/a.pdf"}]


# --- BibTeX excludes duplicates --------------------------------------------------------------


def _keys(text: str) -> list[str]:
    return [e.key for e in bibtexparser.parse_string(text).entries]


@pytest.fixture
def bib(tmp_path: Path):
    conn = db.open_db(tmp_path / "b.sqlite")
    with conn:
        ids = {
            "dup": db.insert_item(conn, title="Alpha results", year=2020, status="duplicate",
                                  authors=[("Smith", "Jane")]),
            "keep": db.insert_item(conn, title="Alpha results", year=2020,
                                   authors=[("Smith", "Jane")]),
            "other": db.insert_item(conn, title="Beta results", year=2019,
                                    authors=[("Brown", "Bob")]),
        }
        folder = db.get_or_create_folder(conn, "papers")
        for name, item in ids.items():
            db.insert_file(conn, rel_path=f"papers/{name}.pdf", size=1, mtime_ns=1,
                           item_id=item, folder_id=folder)
        gid = db.create_group(conn, "Thesis")
        db.assign_to_group(conn, gid, list(ids.values()))
    yield conn, ids
    conn.close()


def test_bibtex_whole_library_skips_duplicate_items(bib) -> None:
    conn, ids = bib
    text = bibtex.export_bibtex(conn)
    assert text.count("@") == 2
    assert text.count("Alpha results") == 1 and "Beta results" in text


def test_bibtex_every_scope_skips_duplicate_items(bib) -> None:
    conn, ids = bib
    every = ids.values()
    scoped = [
        bibtex.export_bibtex(conn, item_ids=every),
        bibtex.export_bibtex(conn, folder="papers"),
        bibtex.export_bibtex(conn, group="Thesis"),
    ]
    for text in scoped:
        assert text.count("Alpha results") == 1 and "Beta results" in text
    assert bibtex.export_bibtex(conn, item_ids=[ids["dup"]]) == ""


def test_bibtex_keys_do_not_shift_when_an_item_is_marked_duplicate(bib) -> None:
    conn, ids = bib
    keys = _keys(bibtex.export_bibtex(conn))
    assert len(keys) == 2 and len(set(keys)) == 2
    assert "smith2020b" in keys  # the kept item keeps the key it had before (not renumbered)


def test_bibtex_web_and_cli_skip_duplicate_items(bib, tmp_path: Path, capsys) -> None:
    conn, ids = bib
    client = TestClient(create_app(tmp_path / "b.sqlite"), base_url=BASE)
    body = client.get("/export.bib").text
    assert body.count("Alpha results") == 1
    assert client.get(f"/export.bib?ids={ids['dup']}").text == ""
    cfg = tmp_path / "c.toml"
    cfg.write_text(
        f'onedrive_root = "{tmp_path.as_posix()}"\nmailto = "a@b.c"\n'
        f'watched_folders = []\ndb_path = "{(tmp_path / "b.sqlite").as_posix()}"\n'
    )
    assert cli.main(["export-bib", "--config", str(cfg)]) == 0
    assert capsys.readouterr().out.count("Alpha results") == 1
