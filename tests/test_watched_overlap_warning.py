"""The remove preview warns when another watched entry still covers the folder.

Temp config, DB and tree only (reuses the Env of test_watched_ui).
"""

from __future__ import annotations

import re

from tests.test_watched_ui import HX, Env, _token  # noqa: F401  (fixture below)
from tests.test_watched_ui import env  # noqa: F401

WARN = "Still covered by another watched entry"


def _preview(env: Env, folder: str) -> str:
    resp = env.client.post("/watched/remove-preview", data={"folder": folder}, headers=HX)
    assert resp.status_code == 200
    return resp.text


def test_dot_covers_magnetic(env) -> None:
    env.write_config([".", "magnetic"])
    html = _preview(env, "magnetic")
    assert WARN in html
    assert "<code>.</code>" in html
    assert "add these PDFs back as new items" in html


def test_disjoint_entries_show_no_warning(env) -> None:
    env.write_config(["a", "b"])
    (env.root / "a").mkdir(exist_ok=True)
    (env.root / "b").mkdir(exist_ok=True)
    assert WARN not in _preview(env, "a")


def test_removing_the_dot_itself_has_no_warning(env) -> None:
    env.write_config([".", "magnetic"])
    html = _preview(env, ".")
    assert WARN not in html
    assert "Every item with a file" in html


def test_case_and_backslash_variants_match(env) -> None:
    env.write_config(["Papers", "Papers\\\\a"])  # TOML escape: the entry is Papers\a
    html = _preview(env, "Papers\\a")
    assert WARN in html and "<code>Papers</code>" in html
    env.write_config(["PAPERS", "Papers/a"])
    html = _preview(env, "Papers/a")
    assert WARN in html and "<code>PAPERS</code>" in html


def test_sibling_prefix_is_not_a_cover(env) -> None:
    env.write_config(["Papers", "Papers2"])
    (env.root / "Papers2").mkdir(exist_ok=True)
    assert WARN not in _preview(env, "Papers2")


def test_entry_names_are_escaped(env) -> None:
    env.write_config(["A&B", "A&B/<i>x"])
    html = _preview(env, "A&B/<i>x")
    if WARN in html:  # hostile characters may also be refused earlier; never raw
        assert "<i>x" not in html
    assert "<i>x</i>" not in html
    env.write_config(["A&B", "A&B/sub"])
    (env.root / "A&B" / "sub").mkdir(exist_ok=True)
    html = _preview(env, "A&B/sub")
    assert WARN in html and "<code>A&amp;B</code>" in html
    assert not re.search(r"<code>A&B</code>", html)


def test_whole_library_wording(env) -> None:
    env.write_config(["."])
    html = _preview(env, ".")
    assert "removes the whole library" in html
    assert "Every item with a file" in html


def test_warning_does_not_change_token(env) -> None:
    env.write_config([".", "magnetic"])
    first = _token(_preview(env, "magnetic"))
    assert first == _token(_preview(env, "magnetic"))
    env.write_config(["magnetic"])
    assert first == _token(_preview(env, "magnetic"))
