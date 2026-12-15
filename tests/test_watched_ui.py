"""The /watched page and routes.

Temp config (CRLF, like the real one), temp DB, temp tree, fake ScanManager or a
real one with a fake runner. Never the real config, DB or PDFs; no network.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from refdiver import db, folderremove, watchcfg
from refdiver.pipeline import PipelineResult
from refdiver.scanjob import ScanManager
from refdiver.web import create_app

BASE = "http://127.0.0.1:8765"
GOOD = {"Origin": BASE}
HX = {"Origin": BASE, "HX-Request": "true"}
MAILTO = "tester@example.org"


class FakeScan:
    """Stands in for ScanManager: records start() calls, status is set by the test."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.running = False
        self.state: dict[str, Any] = self.idle()
        self.start_result = "started"

    @staticmethod
    def idle() -> dict[str, Any]:
        return {"state": "idle", "folders": [], "started": None, "finished": None,
                "current_file": None, "files_processed": 0, "result": None, "error": None}

    def is_running(self) -> bool:
        return self.running

    def status(self) -> dict[str, Any]:
        return dict(self.state)

    def start(self, folders) -> str:
        if self.running:  # like ScanManager: busy, nothing started
            return "busy"
        self.calls.append(list(folders))
        if self.start_result == "started":
            self.running = True
            self.state = {**self.idle(), "state": "running", "folders": list(folders),
                          "started": "2026-10-16T10:00:00Z"}
        return self.start_result


class Env:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.root = tmp_path / "root"
        for d in ("Papers/a/sub", "Papers/b", "magnetic", "A&B", "it's", "empty"):
            (self.root / d).mkdir(parents=True)
        (self.root / "file.pdf").write_bytes(b"%PDF-1.4 top")
        self.db_path = tmp_path / "lib.sqlite"
        self.config = tmp_path / "config.local.toml"
        self.write_config(["Papers/a", "magnetic", "A&B"])
        self.conn = db.open_db(self.db_path)
        self.scan = FakeScan()
        self.client = TestClient(self.app(), base_url=BASE)

    def app(self):
        return create_app(self.db_path, self.root, MAILTO, config_path=self.config,
                          scan_manager=self.scan)

    def write_config(self, folders: list[str]) -> None:
        entries = ", ".join(f'"{f}"' for f in folders)
        text = (f"# my config\nonedrive_root = '{self.root}'\nmailto = \"{MAILTO}\"\n"
                f"watched_folders = [{entries}]\n")
        self.config.write_bytes(text.replace("\n", "\r\n").encode("utf-8"))

    def config_bytes(self) -> bytes:
        return self.config.read_bytes()

    def listed(self) -> list[str]:
        return watchcfg.read_watch_list(self.config)

    def item(self, title: str, *files: str, **fields) -> int:
        with self.conn:
            item_id = db.insert_item(self.conn, title=title, authors=[("Smith", "Ann")], **fields)
        for rel in files:
            path = db.from_rel_path(rel, self.root)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"%PDF-1.4 " + rel.encode("utf-8"))
            st = path.stat()
            with self.conn:
                folder = db.get_or_create_folder(self.conn, rel.rsplit("/", 1)[0])
                db.insert_file(self.conn, rel_path=rel, size=st.st_size, mtime_ns=st.st_mtime_ns,
                               item_id=item_id, folder_id=folder)
        return item_id

    def counts(self) -> tuple[int, int, int]:
        return tuple(self.conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                     for t in ("items", "files", "folders"))

    def pdf_hashes(self) -> dict[str, str]:
        return {p.relative_to(self.root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(self.root.rglob("*")) if p.is_file()}

    def backups(self) -> list[Path]:
        return folderremove.list_backups(self.db_path)


@pytest.fixture
def env(tmp_path: Path):
    e = Env(tmp_path)
    yield e
    e.conn.close()


def _token(html: str) -> str:
    return re.search(r'name="token" value="([0-9a-f]+)"', html).group(1)


def _make_junction(link: Path, target: Path) -> bool:
    try:
        res = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                             capture_output=True, check=False)
    except OSError:
        return False
    return res.returncode == 0 and link.exists()


def _populate(env: Env) -> dict[str, int]:
    ids = {
        "a1": env.item("Alpha one", "Papers/a/1.pdf", status="matched"),
        "a2": env.item("Alpha two", "Papers/a/sub/2.pdf", status="needs_review"),
        "both": env.item("Shared", "Papers/a/3.pdf", "Papers/b/3.pdf", status="matched"),
        "m": env.item("Magnet", "magnetic/m.pdf", status="matched"),
    }
    with env.conn:
        db.mark_edited(env.conn, ids["a1"], ["title"])
        gid = db.create_group(env.conn, "phd")
        db.assign_to_group(env.conn, gid, [ids["a2"]])
    return ids


# --- page, navigation, list -----------------------------------------------------------


def test_page_lists_entries_with_counts_and_full_path_tooltip(env: Env) -> None:
    _populate(env)
    html = env.client.get("/watched").text
    assert "Papers/a" in html and "magnetic" in html
    row = re.search(r"<code title=\"([^\"]*)\">Papers/a</code></td>\s*<td>(\d+)</td>\s*<td>(\d+)</td>", html)
    assert row, html
    assert row.group(2) == "3" and row.group(3) == "3"  # files 1.pdf, sub/2.pdf, 3.pdf; items a1, a2, both
    assert str(env.root / "Papers" / "a") in row.group(1).replace("&#34;", '"')
    assert "restart" in html.lower() and "watch" in html


def test_list_is_read_from_the_config_on_every_request(env: Env) -> None:
    assert "empty" not in env.client.get("/watched").text.split("Watch list")[1].split("Scan")[0]
    env.write_config(["empty"])
    body = env.client.get("/watched").text
    assert ">empty</code>" in body and ">magnetic</code>" not in body


def test_navigation_links(env: Env) -> None:
    assert 'href="/watched"' in env.client.get("/").text
    assert 'href="/"' in env.client.get("/watched").text


def test_head_has_fontsize_htmx_and_error_swap_config(env: Env) -> None:
    html = env.client.get("/watched").text
    head = html.split("</head>")[0]
    tags = re.findall(r"<script[^>]*fontsize\.js[^>]*>", head)
    assert len(tags) == 1 and "defer" not in tags[0] and "async" not in tags[0]
    assert "/static/htmx.min.js" in head and 'name="htmx-config"' in head
    assert '"[45]..","swap":true' in head
    assert "color-scheme" in head and "dark" not in html.lower()
    assert env.client.get("/static/fontsize.js").status_code == 200


def test_unconfigured_server_answers_503(tmp_path: Path) -> None:
    path = tmp_path / "x.sqlite"
    client = TestClient(create_app(path), base_url=BASE)
    assert client.get("/watched").status_code == 503
    assert client.post("/watched/add", data={"folder": "x"}, headers=GOOD).status_code == 503
    assert client.post("/watched/remove", data={"folder": "x"}, headers=GOOD).status_code == 503
    assert client.get("/watched/browse").status_code == 503


def test_unreadable_config_shows_generic_message(env: Env) -> None:
    env.config.write_bytes(b"this is = not [valid toml")
    resp = env.client.get("/watched")
    assert resp.status_code == 200 and "could not be read or changed" in resp.text
    assert str(env.root) not in resp.text and MAILTO not in resp.text
    resp = env.client.post("/watched/add", data={"folder": "empty"}, headers=HX)
    assert resp.status_code == 500 and "could not be read or changed" in resp.text
    assert env.scan.calls == []


def test_mailto_never_shown(env: Env) -> None:
    assert MAILTO not in env.client.get("/watched").text


# --- add ------------------------------------------------------------------------------


def test_add_valid_folder_changes_only_the_entry_and_starts_one_scan(env: Env) -> None:
    before = env.config_bytes().decode("utf-8")
    resp = env.client.post("/watched/add", data={"folder": "empty"}, headers=HX)
    assert resp.status_code == 200
    assert env.scan.calls == [["empty"]]
    assert env.listed() == ["Papers/a", "magnetic", "A&B", "empty"]
    after = env.config_bytes().decode("utf-8")
    assert after == before.replace('"A&B"]', '"A&B", "empty"]')
    assert "\r\n" in after and "\n" not in after.replace("\r\n", "")
    assert watchcfg.backup_path(env.config).read_bytes().decode("utf-8") == before
    # response: refreshed list and the status block (out of band, polling because running)
    assert ">empty</code>" in resp.text
    assert 'id="watched-scan"' in resp.text and 'hx-swap-oob="true"' in resp.text
    assert 'hx-trigger="every 2s"' in resp.text
    assert "Added" in resp.text


@pytest.mark.parametrize("typed", ["empty", " empty ", "empty\\", "EMPTY"])
def test_add_accepts_spelling_variants_and_stores_on_disk_case(env: Env, typed: str) -> None:
    resp = env.client.post("/watched/add", data={"folder": typed}, headers=HX)
    assert resp.status_code == 200, resp.text
    assert env.scan.calls == [["empty"]]


def test_add_absolute_path_inside_root_is_converted(env: Env) -> None:
    resp = env.client.post("/watched/add", data={"folder": str(env.root / "empty")}, headers=HX)
    assert resp.status_code == 200
    assert env.scan.calls == [["empty"]]


def _refused_cases(env: Env) -> list[tuple[str, str, int]]:
    return [
        ("outside the root", str(env.tmp), 400),
        ("dotdot", "../x", 400),
        ("dotdot inside", "Papers/../empty", 400),
        ("a file", "file.pdf", 400),
        ("missing", "nope", 400),
        ("empty text", "  ", 400),
        ("duplicate", "magnetic", 400),
        ("duplicate other case", "MAGNETIC", 400),
        ("nested inside a watched folder", "Papers/a/sub", 400),
        ("containing a watched folder", "Papers", 400),
    ]


def test_refused_adds_change_nothing_and_start_nothing(env: Env) -> None:
    before = env.config_bytes()
    for label, folder, status in _refused_cases(env):
        resp = env.client.post("/watched/add", data={"folder": folder}, headers=HX)
        assert resp.status_code == status, (label, resp.text)
        assert 'role="alert"' in resp.text, label
        assert env.config_bytes() == before, label
        assert not watchcfg.backup_path(env.config).exists(), label
        assert env.scan.calls == [], label
    assert [p.name for p in env.tmp.glob("*.tmp")] == [] and not list(env.tmp.glob("config.local.toml.*"))


def test_add_junction_out_of_root_refused(env: Env, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    (outside / "inner").mkdir(parents=True)
    if not _make_junction(env.root / "jlink", outside):
        pytest.skip("cannot create a junction here")
    before = env.config_bytes()
    for folder in ("jlink", "jlink/inner"):
        resp = env.client.post("/watched/add", data={"folder": folder}, headers=HX)
        assert resp.status_code == 400 and "outside the OneDrive root" in resp.text
    assert env.config_bytes() == before and env.scan.calls == []


def test_add_nested_message_for_whole_library(env: Env) -> None:
    env.write_config(["."])
    resp = env.client.post("/watched/add", data={"folder": "empty"}, headers=HX)
    assert resp.status_code == 400 and "already covers every folder" in resp.text
    assert env.listed() == ["."] and env.scan.calls == []


def test_add_refused_while_scan_running(env: Env) -> None:
    env.scan.running = True
    env.scan.state = {**FakeScan.idle(), "state": "running", "folders": ["magnetic"]}
    before = env.config_bytes()
    resp = env.client.post("/watched/add", data={"folder": "empty"}, headers=HX)
    assert resp.status_code == 409 and "scan is running" in resp.text
    assert env.config_bytes() == before and env.scan.calls == []


def test_add_keeps_folder_when_scan_cannot_start(env: Env) -> None:
    env.scan.start_result = "busy"
    resp = env.client.post("/watched/add", data={"folder": "empty"}, headers=HX)
    assert resp.status_code == 409 and "was added to the watch list" in resp.text
    assert "empty" in env.listed()


def test_add_twice_second_is_a_duplicate(env: Env) -> None:
    assert env.client.post("/watched/add", data={"folder": "empty"}, headers=HX).status_code == 200
    env.scan.running = False
    assert env.client.post("/watched/add", data={"folder": "empty"}, headers=HX).status_code == 400
    assert env.scan.calls == [["empty"]]


# --- browse ---------------------------------------------------------------------------


def test_browse_lists_only_directories_inside_the_root(env: Env) -> None:
    html = env.client.get("/watched/browse", params={"path": "."}).text
    for name in ("Papers", "magnetic", "A&amp;B", "it&#39;s", "empty"):
        assert name in html
    assert "file.pdf" not in html
    html = env.client.get("/watched/browse", params={"path": "Papers"}).text
    assert ">a</button>" in html and ">b</button>" in html and "Add this folder" in html
    assert 'path=.' in html  # up link goes to the root
    html = env.client.get("/watched/browse", params={"path": "Papers/a"}).text
    assert ">sub</button>" in html and "path=Papers" in html


def test_browse_refusals(env: Env, tmp_path: Path) -> None:
    for path, status in (("..", 400), ("Papers/../..", 400), (str(tmp_path), 400),
                         ("file.pdf", 400), ("missing", 404), ("C:\\Windows", 400)):
        resp = env.client.get("/watched/browse", params={"path": path})
        assert resp.status_code == status, (path, resp.status_code)
        assert 'role="alert"' in resp.text


def test_browse_junction_out_of_root(env: Env, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    (outside / "inner").mkdir(parents=True)
    if not _make_junction(env.root / "jlink", outside):
        pytest.skip("cannot create a junction here")
    assert "jlink" not in env.client.get("/watched/browse", params={"path": "."}).text
    assert env.client.get("/watched/browse", params={"path": "jlink"}).status_code == 400
    assert env.client.get("/watched/browse", params={"path": "jlink/inner"}).status_code == 400


# --- remove preview -------------------------------------------------------------------


def test_remove_preview_numbers_match_folderremove(env: Env) -> None:
    ids = _populate(env)
    resp = env.client.post("/watched/remove-preview", data={"folder": "Papers/a"}, headers=HX)
    assert resp.status_code == 200
    plan = folderremove.preview_remove(env.conn, "Papers/a")
    assert (plan.files, plan.items_deleted, plan.items_kept) == (3, 2, 1)
    html = resp.text
    assert f"{plan.files} file records" in html
    assert f"{plan.items_deleted} items would be deleted" in html
    assert f"{plan.items_kept} items stay" in html
    assert "Alpha one" in html and "Alpha two" in html and "Shared" not in html.split("would be deleted:")[1]
    assert _token(html) == plan.fingerprint
    # loud warning: one edited and one grouped item would be deleted
    assert "Warning" in html and "1 of the items to be deleted were edited by hand" in html
    assert "1 belong to a group" in html
    assert "REMOVE" not in html.split("<form")[1]  # not the whole library: no typed confirmation
    assert env.listed() == ["Papers/a", "magnetic", "A&B"] and env.counts() == (4, 5, 4)
    assert ids  # populated


def test_remove_preview_whole_library_asks_for_typed_word(env: Env) -> None:
    _populate(env)
    env.write_config(["."])
    html = env.client.post("/watched/remove-preview", data={"folder": "."}, headers=HX).text
    assert "removes the whole library" in html and 'name="confirm"' in html and "REMOVE" in html


def test_remove_preview_folder_must_be_a_current_entry(env: Env) -> None:
    for folder in ("empty", "Papers", "papers/a", "Papers/a/", "..", "", "C:\\x"):
        resp = env.client.post("/watched/remove-preview", data={"folder": folder}, headers=HX)
        assert resp.status_code == 400, folder
        assert "not in the watch list" in resp.text


def test_remove_preview_blocked_shows_reason_not_a_confirm_button(env: Env) -> None:
    env.item("Alpha", "Papers/a/1.pdf")
    with env.conn:
        env.conn.execute("CREATE TABLE IF NOT EXISTS rename_ops (id INTEGER PRIMARY KEY, state TEXT)")
        env.conn.execute("INSERT INTO rename_ops (state) VALUES ('pending')")
    plan = folderremove.preview_remove(env.conn, "Papers/a")
    if plan.blocked is None:
        pytest.skip("no blocker produced by this schema")
    html = env.client.post("/watched/remove-preview", data={"folder": "Papers/a"}, headers=HX).text
    assert "Cannot be removed now" in html and 'action="/watched/remove"' not in html
    resp = env.client.post("/watched/remove", data={"folder": "Papers/a", "token": plan.fingerprint},
                           headers=HX)
    assert resp.status_code == 409 and "Papers/a" in env.listed()


# --- remove ---------------------------------------------------------------------------


def _preview_token(env: Env, folder: str) -> str:
    return _token(env.client.post("/watched/remove-preview", data={"folder": folder}, headers=HX).text)


def test_remove_deletes_exactly_the_preview_keeps_pdfs_writes_backups(env: Env) -> None:
    ids = _populate(env)
    pdfs = env.pdf_hashes()
    before_cfg = env.config_bytes().decode("utf-8")
    token = _preview_token(env, "Papers/a")
    resp = env.client.post("/watched/remove", data={"folder": "Papers/a", "token": token}, headers=HX)
    assert resp.status_code == 200, resp.text
    assert env.listed() == ["magnetic", "A&B"]
    assert env.config_bytes().decode("utf-8") == before_cfg.replace('"Papers/a", ', "")
    assert watchcfg.backup_path(env.config).read_bytes().decode("utf-8") == before_cfg
    remaining = {r[0] for r in env.conn.execute("SELECT id FROM items")}
    assert remaining == {ids["both"], ids["m"]}
    files = {r[0] for r in env.conn.execute("SELECT rel_path FROM files")}
    assert files == {"Papers/b/3.pdf", "magnetic/m.pdf"}  # the shared item lost only the removed file
    assert env.pdf_hashes() == pdfs
    backups = env.backups()
    assert len(backups) == 1
    assert str(backups[0]) in resp.text
    assert "2 items deleted; 1 items kept" in resp.text
    assert "config.local.toml.bak" in resp.text and "Restart" in resp.text
    assert 'id="watched-list" hx-swap-oob="innerHTML"' in resp.text
    assert ">Papers/a</code>" not in resp.text.split('id="watched-list"')[1]


def test_remove_wrong_token_refused_with_fresh_preview(env: Env) -> None:
    _populate(env)
    before, cfg = env.counts(), env.config_bytes()
    token = _preview_token(env, "Papers/a")
    env.item("New arrival", "Papers/a/new.pdf")  # the library changes after the preview
    for bad in ("", "0" * 64, token):  # the last one is stale now
        resp = env.client.post("/watched/remove", data={"folder": "Papers/a", "token": bad}, headers=HX)
        assert resp.status_code == 409 and "library changed" in resp.text
        assert _token(resp.text) != token
        assert env.config_bytes() == cfg and env.backups() == []
    assert env.counts() == (before[0] + 1, before[1] + 1, before[2])


def test_whole_library_needs_typed_remove(env: Env) -> None:
    _populate(env)
    env.write_config(["."])
    cfg, counts = env.config_bytes(), env.counts()
    token = _preview_token(env, ".")
    for typed in (None, "", "remove", "yes", "REMOVE please"):
        data = {"folder": ".", "token": token}
        if typed is not None:
            data["confirm"] = typed
        resp = env.client.post("/watched/remove", data=data, headers=HX)
        assert resp.status_code == 400 and "REMOVE" in resp.text, typed
        assert env.config_bytes() == cfg and env.counts() == counts and env.backups() == []
    resp = env.client.post("/watched/remove", data={"folder": ".", "token": token, "confirm": "REMOVE"},
                           headers=HX)
    assert resp.status_code == 200
    assert env.listed() == [] and env.counts()[0] == 0 and len(env.backups()) == 1


def test_remove_folder_not_in_list_refused(env: Env) -> None:
    _populate(env)
    cfg, counts = env.config_bytes(), env.counts()
    token = _preview_token(env, "Papers/a")
    for folder in ("Papers", "papers/a", "Papers/b", "Papers/a/sub", ".", "empty", ""):
        resp = env.client.post("/watched/remove", data={"folder": folder, "token": token}, headers=HX)
        assert resp.status_code == 400, folder
    assert env.config_bytes() == cfg and env.counts() == counts and env.backups() == []


def test_remove_refused_while_scan_running(env: Env) -> None:
    _populate(env)
    token = _preview_token(env, "Papers/a")
    cfg, counts = env.config_bytes(), env.counts()
    env.scan.running = True
    env.scan.state = {**FakeScan.idle(), "state": "running", "folders": ["magnetic"]}
    resp = env.client.post("/watched/remove", data={"folder": "Papers/a", "token": token}, headers=HX)
    assert resp.status_code == 409 and "scan is running" in resp.text
    assert env.config_bytes() == cfg and env.counts() == counts and env.backups() == []


def test_db_failure_after_config_edit_restores_the_entry(env: Env, monkeypatch) -> None:
    _populate(env)
    token = _preview_token(env, "Papers/a")
    counts = env.counts()

    def boom(*args, **kwargs):
        raise RuntimeError("disk on fire /secret/path")

    monkeypatch.setattr(folderremove, "apply_remove", boom)
    resp = env.client.post("/watched/remove", data={"folder": "Papers/a", "token": token}, headers=HX)
    assert resp.status_code == 500
    assert "RuntimeError" in resp.text and "/secret/path" not in resp.text
    assert "put back" in resp.text
    assert sorted(env.listed()) == sorted(["Papers/a", "magnetic", "A&B"])
    assert env.counts() == counts


def test_db_refusal_after_config_edit_restores_the_entry(env: Env, monkeypatch) -> None:
    _populate(env)
    token = _preview_token(env, "magnetic")

    def refuse(*args, **kwargs):
        raise folderremove.FolderRemoveError("The library changed since the preview")

    monkeypatch.setattr(folderremove, "apply_remove", refuse)
    resp = env.client.post("/watched/remove", data={"folder": "magnetic", "token": token}, headers=HX)
    assert resp.status_code == 409 and "library changed since the preview" in resp.text
    assert "magnetic" in env.listed()


def test_failed_restore_is_reported_loudly(env: Env, monkeypatch) -> None:
    _populate(env)
    token = _preview_token(env, "magnetic")

    def boom(*args, **kwargs):
        raise RuntimeError("x")

    def no_restore(*args, **kwargs):
        raise watchcfg.WatchConfigError("cannot")

    monkeypatch.setattr(folderremove, "apply_remove", boom)
    monkeypatch.setattr(watchcfg, "add_folder", no_restore)
    resp = env.client.post("/watched/remove", data={"folder": "magnetic", "token": token}, headers=HX)
    assert resp.status_code == 500 and "WARNING" in resp.text and "config.local.toml.bak" in resp.text
    assert "magnetic" not in env.listed()
    bak = watchcfg.backup_path(env.config).read_text(encoding="utf-8")
    assert '"magnetic"' in bak  # the previous config can restore it


def test_remove_of_a_folder_with_no_records_just_updates_the_config(env: Env) -> None:
    token = _preview_token(env, "A&B")
    resp = env.client.post("/watched/remove", data={"folder": "A&B", "token": token}, headers=HX)
    assert resp.status_code == 200 and "No library records were under this folder" in resp.text
    assert "A&B" not in env.listed() and env.backups() == []


def test_double_confirm_second_is_refused(env: Env) -> None:
    _populate(env)
    token = _preview_token(env, "magnetic")
    data = {"folder": "magnetic", "token": token}
    assert env.client.post("/watched/remove", data=data, headers=HX).status_code == 200
    assert env.client.post("/watched/remove", data=data, headers=HX).status_code == 400
    assert len(env.backups()) == 1


# --- CSRF -----------------------------------------------------------------------------


@pytest.mark.parametrize("path,data", [
    ("/watched/add", {"folder": "empty"}),
    ("/watched/remove-preview", {"folder": "magnetic"}),
    ("/watched/remove", {"folder": "magnetic", "token": "x"}),
    ("/watched/scan", {"folder": "magnetic"}),
])
@pytest.mark.parametrize("headers", [
    {}, {"Origin": "null"}, {"Origin": "http://attacker.example"}, {"Origin": "http://127.0.0.1:9999"},
    {"Origin": BASE, "Sec-Fetch-Site": "cross-site"},
])
def test_bad_or_missing_origin_gives_403(env: Env, path, data, headers) -> None:
    _populate(env)
    cfg, counts = env.config_bytes(), env.counts()
    resp = env.client.post(path, data=data, headers=headers)
    assert resp.status_code == 403
    assert env.config_bytes() == cfg and env.counts() == counts and env.scan.calls == []


# --- scan status ----------------------------------------------------------------------


def test_scan_fragment_idle(env: Env) -> None:
    html = env.client.get("/watched/scan").text
    assert "No scan has run" in html and "hx-trigger" not in html


def test_scan_fragment_running_polls_and_shows_progress(env: Env) -> None:
    env.scan.running = True
    env.scan.state = {**FakeScan.idle(), "state": "running", "folders": ["magnetic"],
                      "started": "2026-10-16T10:00:00Z", "current_file": "magnetic/m.pdf",
                      "files_processed": 7}
    html = env.client.get("/watched/scan").text
    assert 'hx-get="/watched/scan"' in html and 'hx-trigger="every 2s"' in html
    assert "7 files processed so far" in html and "magnetic/m.pdf" in html
    assert " of " not in html.split("processed so far")[0].split("<p>")[-1]  # no "x of total"
    assert "hx-swap-oob" not in html and 'id="watched-list"' not in html  # no list refresh while running
    assert "Scanning" in env.client.get("/watched").text


def test_scan_fragment_done_shows_summary_and_stops_polling(env: Env) -> None:
    env.scan.state = {**FakeScan.idle(), "state": "done", "folders": ["magnetic"],
                      "finished": "2026-10-16T10:05:00Z", "files_processed": 3,
                      "result": {"summary": "matched:        2\nneeds review:   1"}}
    html = env.client.get("/watched/scan", headers={"HX-Request": "true"}).text
    assert "Scan finished" in html and "matched:        2" in html
    assert "hx-trigger" not in html
    assert 'id="watched-list" hx-swap-oob="innerHTML"' in html  # counts refresh when the poll sees the end


def test_scan_fragment_failed_shows_error_and_retry(env: Env) -> None:
    env.scan.state = {**FakeScan.idle(), "state": "failed", "folders": ["magnetic", "gone"],
                      "error": "RuntimeError: boom"}
    html = env.client.get("/watched/scan").text
    assert "Scan failed" in html and "RuntimeError: boom" in html
    assert 'hx-post="/watched/scan"' in html and 'value="magnetic"' in html
    assert 'value="gone"' not in html  # only folders still in the list can be retried
    assert "hx-trigger" not in html and "stays in the watch list" in html


def test_retry_scan_starts_a_current_entry_only(env: Env) -> None:
    resp = env.client.post("/watched/scan", data={"folder": "magnetic"}, headers=HX)
    assert resp.status_code == 200 and env.scan.calls == [["magnetic"]]
    assert 'hx-trigger="every 2s"' in resp.text
    env.scan.calls.clear()
    env.scan.running = False
    for folder in ("empty", "Papers", "..", ""):
        resp = env.client.post("/watched/scan", data={"folder": folder}, headers=HX)
        assert resp.status_code == 400
    assert env.scan.calls == []
    env.scan.running = True
    assert env.client.post("/watched/scan", data={"folder": "magnetic"}, headers=HX).status_code == 409
    assert env.scan.calls == []


# --- escaping -------------------------------------------------------------------------


def test_names_with_ampersand_and_quote_are_escaped_everywhere(env: Env) -> None:
    env.write_config(["A&B", "it's", "empty"])
    env.item("T<b>x</b>&\"q\"", "A&B/1.pdf")
    env.item("It's", "it's/2.pdf")
    env.scan.state = {**FakeScan.idle(), "state": "failed", "folders": ["A&B", "it's"],
                      "error": "bad <script>alert(1)</script>"}
    bodies = [
        env.client.get("/watched").text,
        env.client.get("/watched/browse", params={"path": "."}).text,
        env.client.get("/watched/scan").text,
        env.client.post("/watched/remove-preview", data={"folder": "A&B"}, headers=HX).text,
        env.client.post("/watched/remove-preview", data={"folder": "it's"}, headers=HX).text,
        env.client.post("/watched/add", data={"folder": "it's/<x>"}, headers=HX).text,
        env.client.post("/watched/scan", data={"folder": "<img>"}, headers=HX).text,
    ]
    for body in bodies:
        assert "<script>alert" not in body and "<b>x</b>" not in body and "<img>" not in body
    page = bodies[0]
    assert "A&amp;B" in page and "A&B</code>" not in page and "it&#39;s" in page
    assert "A&amp;B" in bodies[1] and "it&#39;s" in bodies[1]
    assert "&lt;script&gt;alert(1)" in bodies[2] and 'value="A&amp;B"' in bodies[2]
    assert "T&lt;b&gt;x&lt;/b&gt;" in bodies[3]
    # a removal result escapes the folder name too
    token = _token(bodies[3])
    done = env.client.post("/watched/remove", data={"folder": "A&B", "token": token}, headers=HX).text
    assert "<code>A&amp;B</code>" in done and "<code>A&B</code>" not in done


# --- real ScanManager with a fake runner ----------------------------------------------


def test_add_runs_a_real_scan_manager_with_a_fake_runner(env: Env) -> None:
    calls: list[tuple] = []
    release = threading.Event()

    def runner(conn, root, folders, client, *, hydrate, on_file):
        calls.append((list(folders), hydrate))
        on_file("empty/x.pdf")
        assert release.wait(10)
        return PipelineResult(matched=["empty/x.pdf"])

    manager = ScanManager(env.db_path, env.root, MAILTO, runner=runner,
                          client_factory=lambda conn, mailto: object())
    client = TestClient(create_app(env.db_path, env.root, MAILTO, config_path=env.config,
                                   scan_manager=manager), base_url=BASE)
    resp = client.post("/watched/add", data={"folder": "empty"}, headers=HX)
    assert resp.status_code == 200 and 'hx-trigger="every 2s"' in resp.text
    while manager.status()["files_processed"] < 1:
        pass
    assert "1 files processed so far" in client.get("/watched/scan").text
    assert client.post("/watched/add", data={"folder": "Papers/b"}, headers=HX).status_code == 409
    release.set()
    assert manager.wait(10)
    html = client.get("/watched/scan").text
    assert "Scan finished" in html and "matched:        1" in html and "hx-trigger" not in html
    assert calls == [(["empty"], False)]


def test_default_scan_manager_is_real_when_root_and_mailto_given(env: Env) -> None:
    app = create_app(env.db_path, env.root, MAILTO, config_path=env.config)
    html = TestClient(app, base_url=BASE).get("/watched/scan").text
    assert "No scan has run" in html


# --- review fixes ------------------------------------------------------------------


@pytest.mark.parametrize("change", ["hand edit", "group"])
def test_remove_refused_when_an_item_is_edited_or_grouped_after_the_preview(env: Env, change) -> None:
    """The preview's hand-edit / group warning must still be true when the removal runs."""
    ids = _populate(env)
    token = _preview_token(env, "magnetic")  # Magnet: not edited, not grouped
    with env.conn:  # e.g. the panel in another tab, between preview and confirm
        if change == "hand edit":
            db.mark_edited(env.conn, ids["m"], ["year"])
        else:
            db.assign_to_group(env.conn, db.create_group(env.conn, "later"), [ids["m"]])
    before, cfg = env.counts(), env.config_bytes()
    resp = env.client.post("/watched/remove", data={"folder": "magnetic", "token": token}, headers=HX)
    assert resp.status_code == 409 and "library changed" in resp.text
    assert env.counts() == before and env.config_bytes() == cfg and env.backups() == []
    warning = "1 of the items to be deleted were edited by hand" if change == "hand edit" else "1 belong to a group"
    assert warning in resp.text  # the fresh preview announces it
    assert _token(resp.text) != token


def test_add_forms_drop_a_second_submit_while_one_is_in_flight(env: Env) -> None:
    """A double click on Add must not queue a second add (its 'already watched' hid the result)."""
    page = env.client.get("/watched").text
    browse = env.client.get("/watched/browse", params={"path": "Papers"}).text
    forms = re.findall(r"<form[^>]*hx-post=\"/watched/add\"[^>]*>", page + browse)
    assert len(forms) >= 3  # the typed form, "Add this folder", one per listed sub-folder
    assert all('hx-sync="this:drop"' in f for f in forms), forms
