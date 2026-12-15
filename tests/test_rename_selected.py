"""Rename the rows selected in the library table: ``/rename/selected/*``.

Temp dirs and databases only. The routes answer with a fragment for ``#panel``
and share ``run_preview`` / ``run_apply`` / ``run_undo`` with ``/rename``.
"""

from __future__ import annotations

import builtins
import os
import re
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from refdiver import db, scan
from refdiver.web import create_app

BASE = "http://127.0.0.1:8765"
GOOD = {"Origin": BASE}
PREVIEW, APPLY, UNDO = "/rename/selected/preview", "/rename/selected/apply", "/rename/selected/undo"


class Lib:
    """Temp OneDrive root, local DB and a client. Items: 1 Smith, 2 Jones, 3 Brown (matched),
    4 Draft (needs_review), 5 Cloud (matched, cloud-only)."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "OneDrive"
        (self.root / "Papers").mkdir(parents=True)
        self.db_path = tmp_path / "lib.sqlite"
        conn = db.open_db(self.db_path)
        with conn:
            folder = db.get_or_create_folder(conn, "Papers")
            rows = [
                ("p1.pdf", "Smith", 2020, "matched"),
                ("p2.pdf", "Jones", 2019, "matched"),
                ("p3.pdf", "Brown", 2018, "matched"),
                ("p4.pdf", "Draft", 2017, "needs_review"),
                ("p5.pdf", "Cloud", 2016, "matched"),
            ]
            for name, family, year, status in rows:
                path = self.root / "Papers" / name
                path.write_bytes(b"%PDF " + name.encode())
                item = db.insert_item(conn, title="T", year=year, status=status,
                                      authors=[(family, "")])
                fid = db.insert_file(conn, rel_path=f"Papers/{name}", size=path.stat().st_size,
                                     mtime_ns=path.stat().st_mtime_ns, item_id=item,
                                     folder_id=folder)
                if name == "p5.pdf":
                    db.update_file(conn, fid, cloud_only=True)
        conn.close()
        self.client = TestClient(create_app(self.db_path, self.root), base_url=BASE)

    def names(self) -> set[str]:
        return set(os.listdir(self.root / "Papers"))

    def snapshot(self) -> tuple:
        disk = sorted(
            (str(p.relative_to(self.root)), p.stat().st_size, p.stat().st_mtime_ns)
            for p in self.root.rglob("*")
        )
        conn = db.connect(self.db_path)
        try:
            return disk, list(conn.iterdump())
        finally:
            conn.close()

    def post(self, path: str, data: dict, headers: dict | None = GOOD):
        return self.client.post(path, data=data, headers=headers)


@pytest.fixture
def lib(tmp_path: Path) -> Lib:
    return Lib(tmp_path)


def token(html: str) -> str:
    return re.search(r'name="token" value="([0-9a-f]+)"', html).group(1)


def batch_id(html: str) -> str:
    return re.search(r'name="batch_id" value="(\d+)"', html).group(1)


ORIGINAL = {"p1.pdf", "p2.pdf", "p3.pdf", "p4.pdf", "p5.pdf"}


# --- preview --------------------------------------------------------------------------


def test_preview_two_ids_touches_nothing(lib: Lib) -> None:
    before = lib.snapshot()
    resp = lib.post(PREVIEW, {"ids": ["1", "2"], "template": "author_year"})
    assert resp.status_code == 200
    html = resp.text
    assert "Papers/Smith_2020.pdf" in html and "Papers/Jones_2019.pdf" in html
    assert "Brown" not in html and "p3.pdf" not in html  # not selected
    assert "2 to rename, 0 skipped" in html
    assert 'name="confirm"' in html and token(html)
    assert html.count('name="ids"') >= 4  # preview and apply forms carry both ids
    assert "data-panel-close" in html  # same close button as the item panel
    assert lib.snapshot() == before and lib.names() == ORIGINAL


def test_preview_template_choice_and_custom(lib: Lib) -> None:
    default = lib.post(PREVIEW, {"ids": ["1"]}).text  # default template
    assert "Papers/Smith_2020.pdf" in default
    assert 'value="author_year" checked' in default
    title = lib.post(PREVIEW, {"ids": ["1"], "template": "author-year-title"}).text
    assert "Papers/Smith-2020-T.pdf" in title
    custom = lib.post(PREVIEW, {"ids": ["1"], "template": "custom", "pattern": "{year} {author}"})
    assert custom.status_code == 200 and "Papers/2020 Smith.pdf" in custom.text
    assert 'value="custom" checked' in custom.text and "{year} {author}" in custom.text
    assert lib.names() == ORIGINAL


def test_preview_errors_are_escaped(lib: Lib) -> None:
    resp = lib.post(PREVIEW, {"ids": ["1"], "template": "custom", "pattern": "<script>{evil}"})
    assert resp.status_code == 400
    assert "<script>" not in resp.text and "&lt;script&gt;" in resp.text
    assert lib.names() == ORIGINAL


def test_paths_are_escaped(lib: Lib) -> None:
    conn = db.connect(lib.db_path)
    with conn:
        conn.execute("UPDATE files SET rel_path = 'Papers/a&b.pdf' WHERE rel_path = 'Papers/p1.pdf'")
    conn.close()
    (lib.root / "Papers" / "p1.pdf").rename(lib.root / "Papers" / "a&b.pdf")
    html = lib.post(PREVIEW, {"ids": ["1"]}).text
    assert "Papers/a&amp;b.pdf" in html and "a&b.pdf" not in html.replace("a&amp;b.pdf", "")


def test_nothing_selected_gives_message(lib: Lib) -> None:
    before = lib.snapshot()
    for path, data in ((PREVIEW, {}), (PREVIEW, {"ids": [""]}),
                       (APPLY, {"token": "x", "confirm": "yes"})):
        resp = lib.post(path, data)
        assert resp.status_code == 400, path
        assert "Nothing selected" in resp.text and "data-panel-close" in resp.text
    resp = lib.post(PREVIEW, {"ids": ["1", "x"]})
    assert resp.status_code == 400 and "not a list of item ids" in resp.text
    assert lib.snapshot() == before


def test_unknown_id_selects_nothing(lib: Lib) -> None:
    resp = lib.post(PREVIEW, {"ids": ["999"]})
    assert resp.status_code == 200 and "Nothing to rename." in resp.text
    assert "name=\"confirm\"" not in resp.text


# --- apply ----------------------------------------------------------------------------


def test_apply_renames_only_selected_ids(lib: Lib) -> None:
    tok = token(lib.post(PREVIEW, {"ids": ["1", "2"], "template": "author_year"}).text)
    resp = lib.post(APPLY, {"ids": ["1", "2"], "template": "author_year", "token": tok,
                            "confirm": "yes"})
    assert resp.status_code == 200, resp.text
    assert lib.names() == {"Smith_2020.pdf", "Jones_2019.pdf", "p3.pdf", "p4.pdf", "p5.pdf"}
    assert "2 done, 0 failed, 0 skipped" in resp.text and "(batch " in resp.text
    assert 'action="/rename/undo"' not in resp.text and 'hx-post="/rename/selected/undo"' in resp.text
    assert batch_id(resp.text) == "1"
    conn = db.connect(lib.db_path)
    paths = {r[0] for r in conn.execute("SELECT rel_path FROM files")}
    conn.close()
    assert paths == {"Papers/Smith_2020.pdf", "Papers/Jones_2019.pdf", "Papers/p3.pdf",
                     "Papers/p4.pdf", "Papers/p5.pdf"}


def test_apply_needs_confirm(lib: Lib) -> None:
    tok = token(lib.post(PREVIEW, {"ids": ["1", "2"]}).text)
    before = lib.snapshot()
    resp = lib.post(APPLY, {"ids": ["1", "2"], "template": "author_year", "token": tok})
    assert resp.status_code == 400 and "confirmation box" in resp.text
    assert "Papers/Smith_2020.pdf" in resp.text  # the preview stays, so the box can be ticked
    resp = lib.post(APPLY, {"ids": ["1", "2"], "template": "author_year", "token": tok,
                            "confirm": "no"})
    assert resp.status_code == 400
    assert lib.snapshot() == before


def test_token_mismatch_after_library_change_is_409(lib: Lib) -> None:
    form = {"ids": ["1", "2"], "template": "author_year"}
    tok = token(lib.post(PREVIEW, form).text)
    before = lib.snapshot()

    resp = lib.post(APPLY, {**form, "token": "0" * 32, "confirm": "yes"})
    assert resp.status_code == 409 and token(resp.text) == tok  # fresh preview, same plan
    assert lib.snapshot() == before

    # The folder changes after the preview: the target name is taken now.
    (lib.root / "Papers" / "Smith_2020.pdf").write_bytes(b"other")
    resp = lib.post(APPLY, {**form, "token": tok, "confirm": "yes"})
    assert resp.status_code == 409 and "changed since the preview" in resp.text
    assert "Smith_2020_2.pdf" in resp.text and token(resp.text) != tok
    assert lib.names() == ORIGINAL | {"Smith_2020.pdf"}

    # A different selection or template is a different plan, too.
    resp = lib.post(APPLY, {**form, "ids": ["1"], "token": tok, "confirm": "yes"})
    assert resp.status_code == 409
    (lib.root / "Papers" / "Smith_2020.pdf").unlink()
    resp = lib.post(APPLY, {**form, "template": "author-year-title", "token": tok,
                            "confirm": "yes"})
    assert resp.status_code == 409 and lib.names() == ORIGINAL


# --- rules inherited from rename.py ---------------------------------------------------


def test_non_matched_item_is_skipped(lib: Lib) -> None:
    html = lib.post(PREVIEW, {"ids": ["1", "4"]}).text
    assert "1 to rename, 1 skipped" in html and "item status is needs_review" in html
    tok = token(html)
    resp = lib.post(APPLY, {"ids": ["1", "4"], "template": "author_year", "token": tok,
                            "confirm": "yes"})
    assert resp.status_code == 200
    assert "1 done, 0 failed, 1 skipped" in resp.text
    assert "skipped Papers/p4.pdf: item status is needs_review" in resp.text
    assert lib.names() == {"Smith_2020.pdf", "p2.pdf", "p3.pdf", "p4.pdf", "p5.pdf"}


def test_only_skipped_selection_has_nothing_to_apply(lib: Lib) -> None:
    html = lib.post(PREVIEW, {"ids": ["4"]}).text
    assert "0 to rename, 1 skipped" in html and 'name="confirm"' not in html


def test_cloud_only_file_renamed_without_opening(lib: Lib, monkeypatch) -> None:
    path = lib.root / "Papers" / "p5.pdf"
    mtime = path.stat().st_mtime_ns
    real_offline = False
    if sys.platform == "win32":
        import ctypes

        k32 = ctypes.windll.kernel32
        attrs = k32.GetFileAttributesW(str(path))
        real_offline = bool(k32.SetFileAttributesW(str(path), attrs | scan.FILE_ATTRIBUTE_OFFLINE))
    real_open, real_os_open = builtins.open, os.open
    forbidden = {"p5.pdf", "Cloud_2016.pdf"}

    def check(file) -> None:
        if not isinstance(file, int) and os.path.basename(os.fspath(file)) in forbidden:
            raise AssertionError(f"file was opened: {file}")

    monkeypatch.setattr(builtins, "open", lambda f, *a, **k: (check(f), real_open(f, *a, **k))[1])
    monkeypatch.setattr(os, "open", lambda p, *a, **k: (check(p), real_os_open(p, *a, **k))[1])
    monkeypatch.setattr(scan, "hash_file", lambda p: pytest.fail("hashed"))
    try:
        form = {"ids": ["5"], "template": "author_year"}
        html = lib.post(PREVIEW, form).text
        assert "Papers/Cloud_2016.pdf" in html
        resp = lib.post(APPLY, {**form, "token": token(html), "confirm": "yes"})
        assert resp.status_code == 200 and "1 done" in resp.text
        new = lib.root / "Papers" / "Cloud_2016.pdf"
        assert new.stat().st_mtime_ns == mtime
        if real_offline:
            assert scan.file_attributes(new.stat()) & scan.FILE_ATTRIBUTE_OFFLINE
        conn = db.connect(lib.db_path)
        row = db.get_file_by_path(conn, "Papers/Cloud_2016.pdf")
        conn.close()
        assert row["cloud_only"] == 1 and row["mtime_ns"] == mtime

        resp = lib.post(UNDO, {"batch_id": batch_id(resp.text), "confirm": "yes"})
        assert resp.status_code == 200 and "p5.pdf" in lib.names()
    finally:
        if real_offline:
            k32.SetFileAttributesW(str(lib.root / "Papers" / "p5.pdf"), attrs)


# --- undo -----------------------------------------------------------------------------


def test_undo_restores_names_and_log(lib: Lib) -> None:
    form = {"ids": ["1", "2"], "template": "author_year"}
    applied = lib.post(APPLY, {**form, "token": token(lib.post(PREVIEW, form).text),
                               "confirm": "yes"})
    batch = batch_id(applied.text)
    assert lib.names() != ORIGINAL

    resp = lib.post(UNDO, {"batch_id": batch})  # no confirm
    assert resp.status_code == 400 and "confirmation box" in resp.text
    assert 'hx-post="/rename/selected/undo"' in resp.text  # the form comes back
    assert lib.names() != ORIGINAL

    resp = lib.post(UNDO, {"batch_id": batch, "confirm": "yes"})
    assert resp.status_code == 200, resp.text
    assert "Undo result" in resp.text and "2 done" in resp.text
    assert lib.names() == ORIGINAL
    conn = db.connect(lib.db_path)
    paths = {r[0] for r in conn.execute("SELECT rel_path FROM files")}
    conn.close()
    assert paths == {f"Papers/{n}" for n in ORIGINAL}

    again = lib.post(UNDO, {"batch_id": batch, "confirm": "yes"})  # nothing left
    assert again.status_code == 400 and "nothing left to undo" in again.text


def test_undo_needs_a_batch_id(lib: Lib) -> None:
    for data in ({"confirm": "yes"}, {"batch_id": "x", "confirm": "yes"}):
        resp = lib.post(UNDO, data)
        assert resp.status_code == 400 and "No rename batch given" in resp.text
    assert lib.post(UNDO, {"batch_id": "99", "confirm": "yes"}).status_code == 400


# --- parity with /rename, CSRF, setup -------------------------------------------------


def test_same_plan_and_token_as_rename_page(lib: Lib) -> None:
    """Both UIs call the same run_* functions: identical plan, token and effect."""
    page = lib.post("/rename/preview", {"template": "author_year", "ids": "1,2"}).text
    frag = lib.post(PREVIEW, {"ids": ["1", "2"], "template": "author_year"}).text
    assert token(page) == token(frag)
    # A token from /rename applies through the selected route (and vice versa).
    resp = lib.post(APPLY, {"ids": ["1", "2"], "template": "author_year", "token": token(page),
                            "confirm": "yes"})
    assert resp.status_code == 200 and "2 done" in resp.text
    resp = lib.post("/rename/undo", {"batch_id": batch_id(resp.text), "confirm": "yes"})
    assert resp.status_code == 200 and lib.names() == ORIGINAL


def test_rename_page_batch_can_be_undone_from_history(lib: Lib) -> None:
    form = {"ids": ["3"], "template": "author_year"}
    lib.post(APPLY, {**form, "token": token(lib.post(PREVIEW, form).text), "confirm": "yes"})
    assert "Brown_2018.pdf" in lib.names()
    assert 'action="/rename/undo"' in lib.client.get("/rename").text


@pytest.mark.parametrize(
    "headers",
    [{}, {"Origin": "null"}, {"Origin": "http://attacker.example"},
     {"Origin": "http://127.0.0.1:9999"}, {"Referer": "http://attacker.example/x"},
     {"Origin": BASE, "Sec-Fetch-Site": "cross-site"}],
)
def test_post_without_valid_origin_rejected(lib: Lib, headers) -> None:
    before = lib.snapshot()
    for path, data in ((PREVIEW, {"ids": ["1"]}),
                       (APPLY, {"ids": ["1"], "token": "x", "confirm": "yes"}),
                       (UNDO, {"batch_id": "1", "confirm": "yes"})):
        assert lib.post(path, data, headers).status_code == 403, (headers, path)
    assert lib.snapshot() == before


def test_routes_unavailable_without_root(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path / "x.sqlite"), base_url=BASE)
    for path, data in ((PREVIEW, {"ids": ["1"]}),
                       (APPLY, {"ids": ["1"], "token": "x", "confirm": "yes"}),
                       (UNDO, {"batch_id": "1", "confirm": "yes"})):
        resp = client.post(path, data=data, headers=GOOD)
        assert resp.status_code == 503 and "OneDrive root" in resp.text, path


def test_table_has_button_and_panel_has_no_rename_form(lib: Lib) -> None:
    html = lib.client.get("/").text
    assert 'hx-post="/rename/selected/preview"' in html
    assert 'hx-include="[name=ids]:checked"' in html and "Rename selected" in html
    # The button is not inside the group-action form.
    assert html.index("</form>", html.index('id="bulk"')) < html.index("rename-selected-btn")
    panel = lib.client.get("/items/1/panel")
    assert panel.status_code == 200 and "rename-selected" not in panel.text
