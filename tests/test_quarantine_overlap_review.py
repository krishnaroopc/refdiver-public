"""Gaps found while verifying overlap warning.

Temp config, DB and tree only; no network, no real PDFs.
"""

from __future__ import annotations

import ctypes
import re
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

from refdiver import db
from tests.test_watched_ui import HX, Env, _make_junction, _token
from tests.test_watched_ui import env  # noqa: F401  (fixture)

WARN = "Still covered by another watched entry"


def _covered(html: str) -> list[str] | None:
    m = re.search(WARN + r":\s*(.*?)\.\s*The next scan", html, re.S)
    return re.findall(r"<code>(.*?)</code>", m.group(1)) if m else None


def _preview(env: Env, folder: str) -> str:
    resp = env.client.post("/watched/remove-preview", data={"folder": folder}, headers=HX)
    assert resp.status_code == 200
    return resp.text


# --- The warning ---------------------------------------------------------------------


def test_preview_shown_again_after_a_stale_token_still_warns(env) -> None:
    """The 409 re-preview is the one the user confirms from next; it must keep the warning."""
    env.write_config([".", "magnetic"])
    env.item("Mag one", "magnetic/m1.pdf", status="matched")
    token = _token(_preview(env, "magnetic"))
    env.item("Mag two", "magnetic/m2.pdf", status="matched")  # the library changes
    resp = env.client.post("/watched/remove", data={"folder": "magnetic", "token": token},
                           headers=HX)
    assert resp.status_code == 409 and "Nothing was removed" in resp.text
    assert _covered(resp.text) == ["."]
    assert env.listed() == [".", "magnetic"]


@pytest.mark.skipif(sys.platform != "win32", reason="junctions and 8.3 names are Windows only")
def test_junction_and_short_name_spellings_of_a_covering_entry_warn(env) -> None:
    if not _make_junction(env.root / "LinkPapers", env.root / "Papers"):
        pytest.skip("cannot create a junction here")
    env.write_config(["LinkPapers", "Papers/a"])
    assert _covered(_preview(env, "Papers/a")) == ["LinkPapers"]
    env.write_config(["Papers", "LinkPapers/a"])
    assert _covered(_preview(env, "LinkPapers/a")) == ["Papers"]

    long_dir = env.root / "LongFolderNameForTest"
    (long_dir / "inner").mkdir(parents=True)
    buf = ctypes.create_unicode_buffer(1024)
    if not ctypes.windll.kernel32.GetShortPathNameW(str(long_dir), buf, len(buf)):
        pytest.skip("no short name")
    short = Path(buf.value).name
    if short.casefold() == long_dir.name.casefold():
        pytest.skip("this volume has no 8.3 short names")
    env.write_config([short, "LongFolderNameForTest/inner"])
    assert _covered(_preview(env, "LongFolderNameForTest/inner")) == [short]


def _dump(path: Path) -> list:
    conn = sqlite3.connect(path)
    try:
        return [(t, sorted(map(repr, conn.execute(f'SELECT * FROM "{t}"'))))
                for (t,) in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
    finally:
        conn.close()


def test_a_covering_entry_changes_neither_the_token_nor_what_is_deleted(env, tmp_path) -> None:
    env.item("Mag one", "magnetic/m1.pdf", status="matched")
    env.item("Both", "magnetic/b.pdf", "Papers/b/b.pdf", status="needs_review")
    env.item("Other", "Papers/a/1.pdf", status="matched")
    env.conn.close()
    pristine = tmp_path / "pristine.sqlite"
    shutil.copy2(env.db_path, pristine)

    results = []
    for entries in ([".", "magnetic"], ["magnetic"]):
        shutil.copy2(pristine, env.db_path)
        env.write_config(entries)
        html = _preview(env, "magnetic")
        assert (_covered(html) is not None) == (entries[0] == ".")
        token = _token(html)
        resp = env.client.post("/watched/remove", data={"folder": "magnetic", "token": token},
                               headers=HX)
        assert resp.status_code == 200
        summary = re.sub(r"<code>[^<]*\.sqlite</code>", "", resp.text.split("Database backup")[0])
        results.append((token, summary, _dump(env.db_path)))
    assert results[0] == results[1]
    env.conn = db.open_db(env.db_path)
