"""Tests for ``watchcfg.rebase_config`` / ``plan_config_rebase``.

The config moves to a larger root: ``onedrive_root`` becomes the new root and
every ``watched_folders`` entry gets the old root's folder as a prefix; every
other byte stays. Everything lives under pytest's tmp_path (temp root tree and
temp config file); the real config.local.toml is never read.
"""

from __future__ import annotations

import dataclasses
import logging
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from refdiver import watchcfg
from refdiver.config import load_config
from refdiver.watchcfg import (
    WatchConfigError,
    backup_path,
    plan_config_rebase,
    rebase_config,
)

SECRET = "secret-mailto@example.org"
PREFIX = "Group x/Papers é"  # spaces and a non-ASCII letter on purpose
CONFIG_NAME = "config.local.toml"


# ------------------------------------------------------------------ builders


def _lit(value: str) -> str:
    return f"'{value}'"


def _dq(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


ARRAYS = [
    ("single-dq", lambda es: "[" + ", ".join(_dq(e) for e in es) + "]"),
    ("single-literal-trailing-comma", lambda es: "[" + ", ".join(_lit(e) for e in es) + ",]"),
    (
        "multi-dq-comments",
        lambda es: "[\n  # first\n" + "".join(f'  {_dq(e)},  # c\n' for e in es) + "]",
    ),
    ("multi-literal-no-trailing-comma", lambda es: "[\n" + ",\n".join(f"    {_lit(e)}" for e in es) + "\n]"),
]

# LF templates; @ROOT@ and @ARR@ are replaced; CRLF is applied afterwards.
CONTEXTS = [
    (
        "root-first-with-decoys",
        "# onedrive_root = 'C:/decoy'\n"
        "onedrive_root = @ROOT@  # the root\n"
        f'mailto = "{SECRET}"\n'
        "note = 'onedrive_root = \"x\" and watched_folders = [\"y\"]'\n"
        "watched_folders = @ARR@\n"
        "# trailing comment\n"
        'db_path = "x.sqlite"\n'
        "[other]\n"
        "onedrive_root = 'keep-me'\n"
        'watched_folders = ["z"]\n',
    ),
    (
        "array-first-root-after",
        "watched_folders = @ARR@  # my folders\n"
        f'mailto = "{SECRET}"\n'
        "\n"
        "onedrive_root = @ROOT@\n"
        "# onedrive_root again, in a comment\n",
    ),
    (
        "array-last-no-final-newline",
        f"mailto = '{SECRET}'\nonedrive_root = @ROOT@\nwatched_folders = @ARR@",
    ),
]

ENTRY_SETS = [
    ["."],
    ["a", "b/sub"],
    ["Ünï cödé/with space"],
]


def _render(template: str, root_text: str, arr_text: str, crlf: bool) -> bytes:
    text = template.replace("@ROOT@", root_text).replace("@ARR@", arr_text)
    if crlf:
        text = text.replace("\n", "\r\n")
    return text.encode("utf-8")


def _prefixed(entries: list[str], prefix: str = PREFIX) -> list[str]:
    return [prefix if e == "." else f"{prefix}/{e}" for e in entries]


@pytest.fixture()
def env(tmp_path: Path) -> SimpleNamespace:
    new_root = tmp_path / "Ünï big root"
    old_root = new_root / "Group x" / "Papers é"
    old_root.mkdir(parents=True)
    cfgdir = tmp_path / "cfg"
    cfgdir.mkdir()
    return SimpleNamespace(
        new_root=new_root, old_root=old_root, cfgdir=cfgdir, path=cfgdir / CONFIG_NAME
    )


def _rebase(env, **kw):
    kw.setdefault("old_root", env.old_root)
    kw.setdefault("new_root", env.new_root)
    kw.setdefault("prefix", PREFIX)
    return rebase_config(env.path, **kw)


def _files(cfgdir: Path) -> list[str]:
    return sorted(os.listdir(cfgdir))


def _simple_config(env, extra: str = "", root_text: str | None = None, arr: str = '["a"]') -> bytes:
    root_text = root_text if root_text is not None else _lit(str(env.old_root))
    text = (
        f"onedrive_root = {root_text}\nmailto = '{SECRET}'\nwatched_folders = {arr}\n{extra}"
    )
    return text.encode("utf-8")


# -------------------------------------------------- byte-exact rewrite


@pytest.mark.parametrize("root_style", ["literal", "basic"])
@pytest.mark.parametrize("crlf", [False, True], ids=["LF", "CRLF"])
@pytest.mark.parametrize("entries", ENTRY_SETS, ids=["dot", "nested", "unicode-space"])
@pytest.mark.parametrize("ctx", CONTEXTS, ids=[c[0] for c in CONTEXTS])
@pytest.mark.parametrize("arr", ARRAYS, ids=[a[0] for a in ARRAYS])
def test_only_root_and_entries_change(env, arr, ctx, entries, crlf, root_style):
    quote = _lit if root_style == "literal" else _dq
    template = ctx[1]
    original = _render(template, quote(str(env.old_root)), arr[1](entries), crlf)
    expected = _render(template, quote(str(env.new_root)), arr[1](_prefixed(entries)), crlf)
    env.path.write_bytes(original)

    result = _rebase(env)

    assert env.path.read_bytes() == expected
    assert backup_path(env.path).read_bytes() == original
    assert result == _prefixed(entries)
    cfg = load_config(env.path)
    assert cfg.onedrive_root == str(env.new_root)
    assert cfg.watched_folders == _prefixed(entries)
    assert cfg.mailto == SECRET
    assert _files(env.cfgdir) == [CONFIG_NAME, CONFIG_NAME + ".bak"]  # no temp file


def test_plan_returns_the_text_that_would_be_written_and_writes_nothing(env):
    original = _simple_config(env, arr='["a", "b/sub"]')
    env.path.write_bytes(original)

    planned = plan_config_rebase(
        env.path, old_root=env.old_root, new_root=env.new_root, prefix=PREFIX
    )

    assert env.path.read_bytes() == original
    assert _files(env.cfgdir) == [CONFIG_NAME]
    _rebase(env)
    assert env.path.read_bytes() == planned.encode("utf-8")


def test_dot_becomes_the_prefix_and_nested_entries_are_prefixed(env):
    env.path.write_bytes(_simple_config(env, arr='[".", "a", "a/b/c"]'))
    assert _rebase(env) == [PREFIX, f"{PREFIX}/a", f"{PREFIX}/a/b/c"]
    assert load_config(env.path).watched_folders == [PREFIX, f"{PREFIX}/a", f"{PREFIX}/a/b/c"]


def test_each_entry_keeps_its_own_quote_style(env):
    env.path.write_bytes(_simple_config(env, arr="['a', \"b\"]"))
    _rebase(env)
    text = env.path.read_text(encoding="utf-8")
    assert text.endswith(f"watched_folders = ['{PREFIX}/a', \"{PREFIX}/b\"]\n")


def test_empty_list_stays_empty(env):
    original = _simple_config(env, arr="[]")
    env.path.write_bytes(original)
    assert _rebase(env) == []
    assert env.path.read_bytes() == original.replace(
        _lit(str(env.old_root)).encode(), _lit(str(env.new_root)).encode()
    )


def test_entries_written_as_backslashes_or_absolute_are_normalised_then_prefixed(env):
    absolute = str(env.old_root / "x" / "y")
    env.path.write_bytes(_simple_config(env, arr=f"['sub\\z', {_lit(absolute)}]"))
    assert _rebase(env) == [f"{PREFIX}/sub/z", f"{PREFIX}/x/y"]


def test_quoted_key_is_found(env):
    text = f"\"onedrive_root\" = '{env.old_root}'\nmailto = 'm'\nwatched_folders = ['a']\n"
    env.path.write_bytes(text.encode("utf-8"))
    _rebase(env)
    assert load_config(env.path).onedrive_root == str(env.new_root)


def test_literal_root_with_an_apostrophe_falls_back_to_a_basic_string(tmp_path):
    new_root = tmp_path / "it's here"
    new_root.mkdir()
    old_root = tmp_path / "old"  # a literal string cannot hold an apostrophe itself
    old_root.mkdir()
    path = tmp_path / CONFIG_NAME
    path.write_bytes(
        f"onedrive_root = '{old_root}'\nmailto = 'm'\nwatched_folders = ['.']\n".encode("utf-8")
    )
    rebase_config(path, old_root=old_root, new_root=new_root, prefix="Papers")
    expected = (
        f"onedrive_root = {_dq(str(new_root))}\nmailto = 'm'\nwatched_folders = ['Papers']\n"
    )
    assert path.read_bytes() == expected.encode("utf-8")
    assert load_config(path).onedrive_root == str(new_root)


# ------------------------------------------------------- an old quarantine_dir key


def test_an_existing_quarantine_dir_line_is_left_alone(env, tmp_path):
    """Duplicates go to the Recycle Bin now; a quarantine_dir line from an old version is kept."""
    original = _simple_config(env, extra=f"quarantine_dir = '{tmp_path / 'q1'}'\n")
    env.path.write_bytes(original)
    _rebase(env)
    text = env.path.read_text(encoding="utf-8")
    assert text.count("quarantine_dir") == 1 and f"quarantine_dir = '{tmp_path / 'q1'}'" in text
    assert load_config(env.path).onedrive_root == str(env.new_root)


# ----------------------------------------------------------- refusals


def test_new_root_that_does_not_exist_is_refused_and_original_untouched(env, tmp_path):
    original = _simple_config(env)
    env.path.write_bytes(original)
    with pytest.raises(WatchConfigError):
        _rebase(env, new_root=tmp_path / "does not exist")
    assert env.path.read_bytes() == original
    assert _files(env.cfgdir) == [CONFIG_NAME]


def test_load_config_is_the_final_gate(env, monkeypatch):
    """Even when the early checks pass, a config ``load_config`` rejects is not written."""
    from refdiver.config import ConfigError

    original = _simple_config(env)
    env.path.write_bytes(original)

    def refuse(_path):
        raise ConfigError(f"bad {SECRET}")

    monkeypatch.setattr(watchcfg, "load_config", refuse)
    with pytest.raises(WatchConfigError) as exc:
        _rebase(env)
    assert SECRET not in str(exc.value)
    assert env.path.read_bytes() == original
    assert _files(env.cfgdir) == [CONFIG_NAME]


def test_loaded_values_must_equal_the_expected_ones(env, monkeypatch):
    original = _simple_config(env)
    env.path.write_bytes(original)
    real_load = watchcfg.load_config
    monkeypatch.setattr(
        watchcfg,
        "load_config",
        lambda p: dataclasses.replace(real_load(p), watched_folders=["something else"]),
    )
    with pytest.raises(WatchConfigError, match="expected values"):
        _rebase(env)
    assert env.path.read_bytes() == original
    assert _files(env.cfgdir) == [CONFIG_NAME]


@pytest.mark.parametrize("prefix", [".", "", "../x", "a/../b", "C:/elsewhere/Papers", "bad|name"])
def test_bad_prefix_is_refused(env, prefix):
    original = _simple_config(env)
    env.path.write_bytes(original)
    with pytest.raises(WatchConfigError):
        _rebase(env, prefix=prefix)
    assert env.path.read_bytes() == original
    assert _files(env.cfgdir) == [CONFIG_NAME]


def test_old_root_must_match_the_config_so_a_second_run_is_refused(env):
    env.path.write_bytes(_simple_config(env))
    _rebase(env)
    after_first = env.path.read_bytes()
    with pytest.raises(WatchConfigError, match="old root"):
        _rebase(env)
    assert env.path.read_bytes() == after_first
    with pytest.raises(WatchConfigError, match="old root"):
        _rebase(env, old_root=env.new_root / "elsewhere")


def test_old_root_comparison_ignores_case_and_trailing_slash(env):
    env.path.write_bytes(_simple_config(env))
    _rebase(env, old_root=str(env.old_root).upper() + "\\")
    assert load_config(env.path).onedrive_root == str(env.new_root)


def test_entry_outside_the_old_root_cannot_be_rebased(env):
    original = _simple_config(env, arr="['a', 'C:/not/under/old/root']")
    env.path.write_bytes(original)
    with pytest.raises(WatchConfigError, match="cannot be rebased"):
        _rebase(env)
    assert env.path.read_bytes() == original


UNSAFE_LAYOUTS = [
    ("multi-line-root-string", "onedrive_root = '''@ROOT@'''\nmailto = 'm'\nwatched_folders = ['a']\n"),
    ("root-only-in-a-table", "mailto = 'm'\nwatched_folders = ['a']\n[t]\nonedrive_root = '@ROOT@'\n"),
    ("root-is-a-number", "onedrive_root = 5\nmailto = 'm'\nwatched_folders = ['a']\n"),
    ("multi-line-entry", "onedrive_root = '@ROOT@'\nmailto = 'm'\nwatched_folders = ['''a''']\n"),
    ("not-a-list", "onedrive_root = '@ROOT@'\nmailto = 'm'\nwatched_folders = 'a'\n"),
    ("invalid-toml", "onedrive_root = '@ROOT@'\nmailto = 'm'\nwatched_folders = [\n"),
]


@pytest.mark.parametrize("layout", UNSAFE_LAYOUTS, ids=[u[0] for u in UNSAFE_LAYOUTS])
def test_unsafe_layouts_are_refused_and_change_nothing(env, layout):
    original = layout[1].replace("@ROOT@", str(env.old_root)).encode("utf-8")
    env.path.write_bytes(original)
    with pytest.raises(WatchConfigError):
        _rebase(env)
    with pytest.raises(WatchConfigError):
        plan_config_rebase(
            env.path, old_root=env.old_root, new_root=env.new_root, prefix=PREFIX
        )
    assert env.path.read_bytes() == original
    assert _files(env.cfgdir) == [CONFIG_NAME]


def test_missing_config_file_is_a_clear_error(env):
    with pytest.raises(WatchConfigError):
        _rebase(env)


# ------------------------------------------------- failures during the write


def test_concurrent_modification_aborts_and_keeps_their_change(env, monkeypatch):
    original = _simple_config(env)
    env.path.write_bytes(original)
    real_load = watchcfg.load_config
    changed = original + b"# edited meanwhile\n"

    def meddling_load(p):
        result = real_load(p)  # the temp file validates fine...
        env.path.write_bytes(changed)  # ...then someone edits the real file
        return result

    monkeypatch.setattr(watchcfg, "load_config", meddling_load)
    with pytest.raises(WatchConfigError, match="changed while"):
        _rebase(env)
    assert env.path.read_bytes() == changed
    assert _files(env.cfgdir) == [CONFIG_NAME]  # no temp, no .bak


def test_replace_failure_leaves_original_and_no_temp_file(env, monkeypatch):
    original = _simple_config(env)
    env.path.write_bytes(original)

    def boom(src, dst):
        raise PermissionError("locked")

    monkeypatch.setattr(watchcfg.os, "replace", boom)
    with pytest.raises(WatchConfigError):
        _rebase(env)
    assert env.path.read_bytes() == original
    assert [n for n in os.listdir(env.cfgdir) if n.endswith(".tmp")] == []


def test_wrong_edit_is_caught_by_the_text_verifier(env, monkeypatch):
    original = _simple_config(env)
    env.path.write_bytes(original)
    monkeypatch.setattr(watchcfg, "quote_entry", lambda value, literal=False: "'bogus'")
    with pytest.raises(WatchConfigError):
        _rebase(env)
    assert env.path.read_bytes() == original
    assert _files(env.cfgdir) == [CONFIG_NAME]


# --------------------------------------------------------- no secret leaks


def test_mailto_and_paths_never_appear_in_errors_or_logs(env, tmp_path, caplog):
    original = _simple_config(env, extra=f"quarantine_dir = '{tmp_path / 'q1'}'\n")
    env.path.write_bytes(original)
    failures = [
        dict(new_root=tmp_path / "missing"),
        dict(prefix="."),
        dict(prefix="bad|name"),
        dict(old_root=tmp_path / "not the root"),
    ]
    messages = []
    with caplog.at_level(logging.DEBUG):
        for kw in failures:
            with pytest.raises(WatchConfigError) as exc:
                _rebase(env, **kw)
            messages.append(str(exc.value))
        _rebase(env)  # and a success
    secrets = [SECRET, "secret-mailto", str(tmp_path), str(env.new_root), "Papers"]
    for text in messages + [caplog.text]:
        for s in secrets:
            assert s not in text
