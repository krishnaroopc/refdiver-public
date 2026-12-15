"""/watched on a much larger root (a user profile).

A temp "profile" root with two OneDrive-like "account" folders and the usual noise
(AppData, dot-folders); temp config (CRLF), temp DB, fake scan manager. Never the
real config, DB or PDFs; no network.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from refdiver import db, folderremove, watchcfg
from refdiver.web import create_app

BASE = "http://127.0.0.1:8765"
HX = {"Origin": BASE, "HX-Request": "true"}
MAILTO = "tester@example.org"
ROOT_MESSAGE = "This is the root folder (your whole profile); pick a folder inside it"

PROFILE_DIRS = (
    "OneDrive - ORG-O365/Papers",
    "OneDrive/Papers2",
    "AppData/Local/x",
    "Application Data",
    ".hidden/inner",
    ".refdiver-trash",
    "Templates",
    "Recent",
    "Documents/Templates",
    "Zeta/sub",
    "Alpha",
    "A&B/.dot",
    "it's",
)


class FakeScan:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.running = False

    def is_running(self) -> bool:
        return self.running

    def status(self) -> dict[str, Any]:
        return {"state": "idle", "folders": [], "started": None, "finished": None,
                "current_file": None, "files_processed": 0, "result": None, "error": None}

    def start(self, folders) -> str:
        self.calls.append(list(folders))
        self.running = True
        return "started"


class Env:
    def __init__(self, tmp_path: Path, watched: list[str] | None = None) -> None:
        self.tmp = tmp_path
        self.root = tmp_path / "profile"
        for d in PROFILE_DIRS:
            (self.root / d).mkdir(parents=True)
        self.db_path = tmp_path / "lib.sqlite"
        self.config = tmp_path / "config.local.toml"
        self.write_config(watched if watched is not None else ["OneDrive - ORG-O365/Papers"])
        self.conn = db.open_db(self.db_path)
        self.scan = FakeScan()
        self.client = TestClient(
            create_app(self.db_path, self.root, MAILTO, config_path=self.config,
                       scan_manager=self.scan),
            base_url=BASE)

    def write_config(self, folders: list[str]) -> None:
        entries = ", ".join(f'"{f}"' for f in folders)
        text = (f"# my config\nonedrive_root = '{self.root}'\nmailto = \"{MAILTO}\"\n"
                f"watched_folders = [{entries}]\n")
        self.config.write_bytes(text.replace("\n", "\r\n").encode("utf-8"))

    def config_bytes(self) -> bytes:
        return self.config.read_bytes()

    def listed(self) -> list[str]:
        return watchcfg.read_watch_list(self.config)

    def browse(self, path: str = ".", **params: str) -> Any:
        return self.client.get("/watched/browse", params={"path": path, **params})

    def assert_untouched(self, before: bytes) -> None:
        assert self.config_bytes() == before
        assert not watchcfg.backup_path(self.config).exists()
        assert self.scan.calls == []
        assert not list(self.tmp.glob("*.tmp"))


@pytest.fixture
def env(tmp_path: Path):
    e = Env(tmp_path)
    yield e
    e.conn.close()


def _names(html: str) -> list[str]:
    """Folder names in the listing, in page order (the ``name`` buttons only)."""
    return re.findall(r'<li><button type="button" class="linklike"[^>]*>(.*?)</button>', html)


def _make_junction(link: Path, target: Path) -> bool:
    try:
        res = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                             capture_output=True, check=False)
    except OSError:
        return False
    return res.returncode == 0 and link.exists()


# --- browse: order and noise -------------------------------------------------------------


def test_browse_lists_onedrive_first_then_alphabetical_and_hides_noise(env: Env) -> None:
    resp = env.browse(".")
    assert resp.status_code == 200
    names = _names(resp.text)
    assert names == ["OneDrive", "OneDrive - ORG-O365", "A&amp;B", "Alpha", "Documents",
                     "it&#39;s", "Zeta"]
    for noise in ("AppData", "Application%20Data", ".hidden", ".refdiver-trash", "Templates", "Recent"):
        assert f"path={noise}" not in resp.text  # no link into a hidden folder
    assert "6 hidden folders" in resp.text and "Show hidden folders" in resp.text
    assert "path=.&amp;hidden=1" in resp.text


def test_browse_hidden_shows_the_noise_and_keeps_the_flag_on_links(env: Env) -> None:
    resp = env.browse(".", hidden="1")
    names = _names(resp.text)
    assert names[:2] == ["OneDrive", "OneDrive - ORG-O365"]
    for noise in ("AppData", "Application Data", ".hidden", ".refdiver-trash", "Templates", "Recent"):
        assert noise in names
    assert "Hide hidden folders" in resp.text and "Show hidden folders" not in resp.text
    assert "path=AppData&amp;hidden=1" in resp.text  # navigation keeps the mode
    inner = env.browse(".hidden", hidden="1").text
    assert ">inner</button>" in inner and "path=.&amp;hidden=1" in inner  # the up link too
    # without the flag the same folder still opens (listing only), but its up link has no flag
    assert "hidden=1" not in env.browse(".hidden").text.replace("Show hidden folders", "")


def test_browse_noise_names_are_only_hidden_directly_under_the_root(env: Env) -> None:
    assert ">Templates</button>" in env.browse("Documents").text
    # dot-folders are hidden at every level
    assert ".dot" not in env.browse("A&B").text.replace("1 hidden folder", "")
    assert ">.dot</button>" in env.browse("A&B", hidden="1").text


def test_watched_parent_is_listed_first(tmp_path: Path) -> None:
    e = Env(tmp_path, watched=["Zeta/sub"])
    try:
        names = _names(e.browse(".").text)
        assert names[:3] == ["OneDrive", "OneDrive - ORG-O365", "Zeta"]
        assert names[3:] == ["A&amp;B", "Alpha", "Documents", "it&#39;s"]
    finally:
        e.conn.close()


def test_junction_out_of_the_root_stays_hidden_in_both_modes(env: Env, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    (outside / "inner").mkdir(parents=True)
    if not _make_junction(env.root / "jlink", outside):
        pytest.skip("cannot create a junction here")
    for params in ({}, {"hidden": "1"}):
        assert "jlink" not in env.browse(".", **params).text
        assert env.browse("jlink", **params).status_code == 400
    assert env.client.post("/watched/add", data={"folder": "jlink"}, headers=HX).status_code == 400
    assert env.scan.calls == []


def test_browse_safety_refusals_are_unchanged_with_the_hidden_flag(env: Env, tmp_path: Path) -> None:
    for path, status in (("..", 400), ("Alpha/../..", 400), (str(tmp_path), 400),
                         ("missing", 404), ("C:\\Windows", 400)):
        resp = env.browse(path, hidden="1")
        assert resp.status_code == status, path
        assert 'role="alert"' in resp.text


def test_typing_a_noise_folder_still_validates_normally(env: Env) -> None:
    resp = env.browse("AppData/Local")
    assert resp.status_code == 200 and ">x</button>" in resp.text
    assert env.client.post("/watched/add", data={"folder": "AppData/missing"},
                           headers=HX).status_code == 400
    resp = env.client.post("/watched/add", data={"folder": "AppData/Local/x"}, headers=HX)
    assert resp.status_code == 200
    assert env.scan.calls == [["AppData/Local/x"]]
    assert env.listed() == ["OneDrive - ORG-O365/Papers", "AppData/Local/x"]


# --- the root itself is refused ----------------------------------------------------------


def test_adding_the_root_is_refused_without_touching_anything(env: Env) -> None:
    before = env.config_bytes()
    for typed in (".", "./", " . ", str(env.root), str(env.root) + "\\", str(env.root).upper()):
        resp = env.client.post("/watched/add", data={"folder": typed}, headers=HX)
        assert resp.status_code == 400, typed
        assert ROOT_MESSAGE in resp.text and 'role="alert"' in resp.text
        env.assert_untouched(before)


def test_root_is_refused_before_the_nesting_checks(tmp_path: Path) -> None:
    for n, watched in enumerate((["."], ["Alpha"])):
        e = Env(tmp_path / f"e{n}", watched=watched)
        try:
            before = e.config_bytes()
            resp = e.client.post("/watched/add", data={"folder": "."}, headers=HX)
            assert resp.status_code == 400 and ROOT_MESSAGE in resp.text
            e.assert_untouched(before)
        finally:
            e.conn.close()


def test_a_link_inside_the_root_that_points_back_at_it_is_refused(env: Env) -> None:
    if not _make_junction(env.root / "self", env.root):
        pytest.skip("cannot create a junction here")
    before = env.config_bytes()
    resp = env.client.post("/watched/add", data={"folder": "self"}, headers=HX)
    assert resp.status_code == 400 and ROOT_MESSAGE in resp.text
    env.assert_untouched(before)


def test_validate_new_folder_root_message_and_allow_root(env: Env) -> None:
    assert watchcfg.validate_new_folder(env.root, ".", []) == (None, ROOT_MESSAGE)
    assert watchcfg.validate_new_folder(env.root, str(env.root), ["Alpha"]) == (None, ROOT_MESSAGE)
    # still the message for a folder under an existing "."
    stored, err = watchcfg.validate_new_folder(env.root, "Alpha", ["."])
    assert stored is None and "already covers every folder" in err
    # the restore path (a failed removal) may put "." back
    assert watchcfg.validate_new_folder(env.root, ".", [], allow_root=True) == (".", None)


def test_page_explains_that_the_root_is_the_profile(env: Env) -> None:
    html = " ".join(env.client.get("/watched").text.split())
    assert "user profile" in html and "root itself" in html
    assert MAILTO not in html


# --- an existing "." keeps working -------------------------------------------------------


def test_existing_dot_entry_renders_and_adding_under_it_says_so(tmp_path: Path) -> None:
    e = Env(tmp_path, watched=["."])
    try:
        html = e.client.get("/watched").text
        assert "<code title=" in html and ">.</code>" in html
        assert "already covers every folder" in html
        resp = e.client.post("/watched/add", data={"folder": "Alpha"}, headers=HX)
        assert resp.status_code == 400 and "already covers every folder" in resp.text
        assert e.listed() == ["."] and e.scan.calls == []
    finally:
        e.conn.close()


def _remove_dot(e: Env) -> Any:
    preview = e.client.post("/watched/remove-preview", data={"folder": "."}, headers=HX)
    assert preview.status_code == 200
    token = re.search(r'name="token" value="([0-9a-f]+)"', preview.text).group(1)
    return token


def test_existing_dot_entry_can_still_be_removed(tmp_path: Path) -> None:
    e = Env(tmp_path, watched=["."])
    try:
        token = _remove_dot(e)
        resp = e.client.post("/watched/remove",
                             data={"folder": ".", "token": token, "confirm": "REMOVE"}, headers=HX)
        assert resp.status_code == 200
        assert e.listed() == []
    finally:
        e.conn.close()


def test_failed_removal_of_dot_puts_it_back_despite_the_root_refusal(tmp_path: Path, monkeypatch) -> None:
    e = Env(tmp_path, watched=["."])
    try:
        token = _remove_dot(e)

        def boom(*args, **kwargs):
            raise RuntimeError("disk on fire")

        monkeypatch.setattr(folderremove, "apply_remove", boom)
        resp = e.client.post("/watched/remove",
                             data={"folder": ".", "token": token, "confirm": "REMOVE"}, headers=HX)
        assert resp.status_code == 500 and "put back" in resp.text
        assert e.listed() == ["."]
    finally:
        e.conn.close()


# --- escaping ----------------------------------------------------------------------------


def test_hostile_names_are_escaped_in_the_listing_and_the_hidden_link(env: Env) -> None:
    for params in ({}, {"hidden": "1"}):
        body = env.browse("A&B", **params).text
        assert "A&B" not in body.replace("A&amp;B", "")  # no raw ampersand-name anywhere
        assert "A&amp;B" in body
    shown = env.browse("A&B").text
    assert "path=A%26B&amp;hidden=1" in shown  # path url-encoded, flag separator escaped
    assert 'path=A%26B"' in env.browse("A&B", hidden="1").text  # the "hide" link has no flag
    root_html = env.browse(".", hidden="1").text
    assert "it&#39;s" in root_html and "it's<" not in root_html
    assert "path=it%27s&amp;hidden=1" in root_html
    # a hostile query value never leaks unescaped
    for value in ('1"><script>alert(1)</script>', "<img>"):
        body = env.browse("Alpha", hidden=value).text
        assert "<script>alert" not in body and "<img>" not in body


# --- the second account ------------------------------------------------------------------


def test_a_folder_in_a_second_account_can_be_added_and_scanned_once(env: Env) -> None:
    before = env.config_bytes().decode("utf-8")
    resp = env.client.post("/watched/add", data={"folder": "onedrive\\PAPERS2"}, headers=HX)
    assert resp.status_code == 200, resp.text
    assert env.scan.calls == [["OneDrive/Papers2"]]  # one scan, the on-disk spelling
    assert env.listed() == ["OneDrive - ORG-O365/Papers", "OneDrive/Papers2"]
    after = env.config_bytes().decode("utf-8")
    assert after == before.replace('Papers"]', 'Papers", "OneDrive/Papers2"]')
    assert "\r\n" in after and "\n" not in after.replace("\r\n", "")
    assert watchcfg.backup_path(env.config).read_bytes().decode("utf-8") == before
    assert ">OneDrive/Papers2</code>" in resp.text


def test_browse_add_button_adds_the_listed_folder(env: Env) -> None:
    listing = env.browse("OneDrive").text
    assert 'name="folder" value="OneDrive/Papers2"' in listing
    assert "Add this folder" in listing
    # the root listing has no "Add this folder" for the root itself
    assert "Add this folder" not in env.browse(".").text
