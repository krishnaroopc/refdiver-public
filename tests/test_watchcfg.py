"""Tests for refdiver.watchcfg (text-level edit of ``watched_folders``).

Everything lives under pytest's tmp_path: a temp root directory and a temp
config file. The real config.local.toml is never read.
"""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path

import pytest

from refdiver import watchcfg
from refdiver.config import load_config
from refdiver.watchcfg import (
    FolderRefusedError,
    WatchConfigError,
    add_folder,
    backup_path,
    normalize_folder,
    read_watch_list,
    remove_folder,
    validate_new_folder,
)

ROOT_MARK = "@ROOT@"
DIRS = ["a", "b", "c", "d", "Folder", "a/sub", "Ünï cödé/with space"]

# (name, old array, array after adding "b", target to remove, array after removing it)
STYLES = [
    ("single", '["a", "c"]', '["a", "c", "b"]', "a", '["c"]'),
    ("single-literal-compact", "['a','c']", "['a','c','b']", "c", "['a']"),
    ("single-trailing-comma", '["a", "c",]', '["a", "c", "b",]', "c", '["a",]'),
    ("single-padded", '[ "a", "c" ]', '[ "a", "c", "b" ]', "a", '[ "c" ]'),
    (
        "multi-comments-trailing-comma",
        '[\n  "a",  # first\n  # standalone\n  "c",\n]',
        '[\n  "a",  # first\n  # standalone\n  "c",\n  "b",\n]',
        "a",
        '[\n  # standalone\n  "c",\n]',
    ),
    (
        "multi-literal-no-trailing-comma",
        "[\n    'a',\n    'c'\n]",
        "[\n    'a',\n    'c',\n    'b'\n]",
        "c",
        "[\n    'a'\n]",
    ),
    ("empty", "[]", '["b"]', None, None),
    ("empty-multi", "[\n  # none yet\n]", '[\n  # none yet\n  "b",\n]', None, None),
]

# (name, prefix before the array, suffix after it); both LF, converted for CRLF
CONTEXTS = [
    (
        "decoys-first",
        '# watched_folders = ["decoy"]\n'
        "onedrive_root = '@ROOT@'\n"
        'mailto = "me@example.org"\n'
        "note = 'watched_folders = [\"x\"]'\n"
        "watched_folders = ",
        '\n# trailing comment\ndb_path = "x.sqlite"\n',
    ),
    (
        "array-first-and-table-with-same-key",
        "watched_folders = ",
        "\nonedrive_root = '@ROOT@'\nmailto = \"me@example.org\"\n\n"
        '[other]\nwatched_folders = ["z"]\n',
    ),
    (
        "array-last-no-final-newline",
        "onedrive_root = '@ROOT@'\nmailto = \"me@example.org\"\nwatched_folders = ",
        "",
    ),
    (
        "comment-after-array",
        "onedrive_root = '@ROOT@'\nwatched_folders = ",
        "  # my folders\nmailto = \"me@example.org\"\n",
    ),
]


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    r = tmp_path / "root"
    for d in DIRS:
        (r / d).mkdir(parents=True)
    (r / "file.pdf").write_bytes(b"%PDF-1.4")
    return r


@pytest.fixture()
def cfgdir(tmp_path: Path) -> Path:
    d = tmp_path / "cfg"
    d.mkdir()
    return d


def _text(root: Path, prefix: str, arr: str, suffix: str, crlf: bool) -> str:
    text = (prefix + arr + suffix).replace(ROOT_MARK, str(root))
    return text.replace("\n", "\r\n") if crlf else text


def _write(cfgdir: Path, text: str) -> Path:
    path = cfgdir / "config.local.toml"
    path.write_bytes(text.encode("utf-8"))
    return path


def _only_config(cfgdir: Path) -> list[str]:
    return sorted(os.listdir(cfgdir))


@pytest.mark.parametrize("crlf", [False, True], ids=["LF", "CRLF"])
@pytest.mark.parametrize("ctx", CONTEXTS, ids=[c[0] for c in CONTEXTS])
@pytest.mark.parametrize("style", STYLES, ids=[s[0] for s in STYLES])
def test_add_keeps_every_other_byte(root, cfgdir, style, ctx, crlf):
    _, old_arr, add_arr, _, _ = style
    _, prefix, suffix = ctx
    before = _text(root, prefix, old_arr, suffix, crlf)
    path = _write(cfgdir, before)
    old_bytes = path.read_bytes()

    stored = add_folder(path, root, "b")

    assert stored == "b"
    expected = _text(root, prefix, add_arr, suffix, crlf)
    assert path.read_bytes() == expected.encode("utf-8")
    cfg = load_config(path)
    assert cfg.watched_folders[-1] == "b"
    assert backup_path(path).read_bytes() == old_bytes
    assert _only_config(cfgdir) == ["config.local.toml", "config.local.toml.bak"]


@pytest.mark.parametrize("crlf", [False, True], ids=["LF", "CRLF"])
@pytest.mark.parametrize("ctx", CONTEXTS, ids=[c[0] for c in CONTEXTS])
@pytest.mark.parametrize(
    "style", [s for s in STYLES if s[3] is not None], ids=[s[0] for s in STYLES if s[3]]
)
def test_remove_keeps_every_other_byte(root, cfgdir, style, ctx, crlf):
    _, old_arr, _, target, rem_arr = style
    _, prefix, suffix = ctx
    path = _write(cfgdir, _text(root, prefix, old_arr, suffix, crlf))
    old_bytes = path.read_bytes()

    assert remove_folder(path, target) == target

    expected = _text(root, prefix, rem_arr, suffix, crlf)
    assert path.read_bytes() == expected.encode("utf-8")
    assert target not in load_config(path).watched_folders
    assert backup_path(path).read_bytes() == old_bytes
    assert _only_config(cfgdir) == ["config.local.toml", "config.local.toml.bak"]


def test_other_table_with_same_key_is_untouched(root, cfgdir):
    text = _text(root, CONTEXTS[1][1], '["a"]', CONTEXTS[1][2], False)
    path = _write(cfgdir, text)
    add_folder(path, root, "b")
    new = path.read_text(encoding="utf-8")
    assert new.endswith('[other]\nwatched_folders = ["z"]\n')
    assert new.startswith('watched_folders = ["a", "b"]\n')


def test_remove_last_entry_gives_empty_list_and_only_a_warning(root, cfgdir, caplog):
    path = _write(cfgdir, _text(root, CONTEXTS[0][1], '["a"]', CONTEXTS[0][2], True))
    remove_folder(path, "a")
    assert b"watched_folders = []\r\n" in path.read_bytes()
    with caplog.at_level(logging.WARNING):
        assert load_config(path).watched_folders == []
    assert any("empty" in r.getMessage() for r in caplog.records)


def test_multi_line_remove_last_entry_stays_loadable(root, cfgdir):
    path = _write(cfgdir, _text(root, CONTEXTS[2][1], '[\n  "a",\n]\n', "", False))
    remove_folder(path, "a")
    assert load_config(path).watched_folders == []


def test_remove_requires_exact_current_entry(root, cfgdir):
    text = _text(root, CONTEXTS[0][1], '["a/sub", "b"]', CONTEXTS[0][2], False)
    path = _write(cfgdir, text)
    for bad in ["a", "A/SUB", "a/sub/", "./a/sub", "", "z", "/", ".."]:
        with pytest.raises(FolderRefusedError):
            remove_folder(path, bad)
    assert path.read_bytes() == text.encode("utf-8")
    assert _only_config(cfgdir) == ["config.local.toml"]


def test_remove_drops_every_identical_entry(root, cfgdir):
    path = _write(cfgdir, _text(root, CONTEXTS[0][1], '["a", "b", "a"]', CONTEXTS[0][2], False))
    remove_folder(path, "a")
    assert load_config(path).watched_folders == ["b"]


def test_unicode_and_spaces_round_trip(root, cfgdir):
    path = _write(cfgdir, _text(root, CONTEXTS[0][1], '["a"]', CONTEXTS[0][2], False))
    stored = add_folder(path, root, "Ünï cödé\\with space")
    assert stored == "Ünï cödé/with space"
    assert read_watch_list(path) == ["a", "Ünï cödé/with space"]
    assert "Ünï cödé/with space".encode("utf-8") in path.read_bytes()
    remove_folder(path, stored)
    assert read_watch_list(path) == ["a"]


def test_multi_line_unicode_entry(root, cfgdir):
    path = _write(cfgdir, _text(root, CONTEXTS[2][1], "[\n  'a',\n]\n", "", False))
    add_folder(path, root, "Ünï cödé/with space")
    assert read_watch_list(path) == ["a", "Ünï cödé/with space"]
    assert "  'Ünï cödé/with space',\n" in path.read_text(encoding="utf-8")


def test_absolute_path_and_case_are_normalised(root, cfgdir):
    path = _write(cfgdir, _text(root, CONTEXTS[0][1], '["b"]', CONTEXTS[0][2], False))
    assert add_folder(path, root, str(root / "folder")) == "Folder"  # on-disk case
    assert add_folder(path, root, "./c/") == "c"
    assert read_watch_list(path) == ["b", "Folder", "c"]


def test_read_watch_list(root, cfgdir):
    path = _write(cfgdir, _text(root, CONTEXTS[0][1], "['a', \"b\"]", CONTEXTS[0][2], False))
    assert read_watch_list(path) == ["a", "b"]


# ---------------------------------------------------------------- refusals


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "../outside",
        "a/../../outside",
        "a\\..\\b",
        "..",
        "missing",
        "file.pdf",
        "a",  # duplicate (current list holds "a")
        "A",  # duplicate, case-insensitive
        "a/sub",  # nested inside a watched folder
        "a/",  # duplicate with trailing slash
        "C:relative",
        "bad|name",
        "b.",  # trailing dot
    ],
)
def test_refused_inputs_leave_config_identical(root, cfgdir, text):
    original = _text(root, CONTEXTS[0][1], '["a"]', CONTEXTS[0][2], True)
    path = _write(cfgdir, original)
    with pytest.raises(FolderRefusedError):
        add_folder(path, root, text)
    assert path.read_bytes() == original.encode("utf-8")
    assert _only_config(cfgdir) == ["config.local.toml"]


def test_absolute_path_outside_root_refused(root, cfgdir, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    original = _text(root, CONTEXTS[0][1], '["a"]', CONTEXTS[0][2], False)
    path = _write(cfgdir, original)
    with pytest.raises(FolderRefusedError, match="outside"):
        add_folder(path, root, str(outside))
    assert path.read_bytes() == original.encode("utf-8")


def test_nested_both_ways_messages(root):
    stored, err = validate_new_folder(root, "a/sub", ["a"])
    assert stored is None and '"a"' in err and "inside" in err
    stored, err = validate_new_folder(root, "a", ["a/sub", "b"])
    assert stored is None and '"a/sub"' in err and "contains" in err
    stored, err = validate_new_folder(root, "b", ["a/sub", "c"])
    assert (stored, err) == ("b", None)


def test_dot_covers_everything(root):
    stored, err = validate_new_folder(root, "a", ["."])
    assert stored is None and "already covers every folder" in err and "remove" in err
    # The root itself is never added (the refusal comes before the nesting checks)
    for current in (["b"], [], ["."]):
        stored, err = validate_new_folder(root, ".", current)
        assert stored is None and "This is the root folder" in err


def test_prefix_that_is_not_a_path_prefix_is_allowed(root):
    # "a" and "ab" are different folders; only whole segments nest.
    (root / "ab").mkdir()
    assert validate_new_folder(root, "ab", ["a"]) == ("ab", None)


def _make_junction(link: Path, target: Path) -> bool:
    try:
        res = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            check=False,
        )
    except OSError:
        return False
    return res.returncode == 0 and link.exists()


def test_junction_out_of_root_refused(root, cfgdir, tmp_path):
    outside = tmp_path / "outside"
    (outside / "inner").mkdir(parents=True)
    link = root / "jlink"
    if not _make_junction(link, outside):
        pytest.skip("cannot create a junction here")
    original = _text(root, CONTEXTS[0][1], '["a"]', CONTEXTS[0][2], True)
    path = _write(cfgdir, original)
    for text in ("jlink", "jlink/inner"):
        with pytest.raises(FolderRefusedError, match="outside"):
            add_folder(path, root, text)
    assert path.read_bytes() == original.encode("utf-8")
    assert _only_config(cfgdir) == ["config.local.toml"]


def test_symlink_out_of_root_refused(root, tmp_path):
    outside = tmp_path / "outside2"
    outside.mkdir()
    link = root / "slink"
    try:
        os.symlink(outside, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create a symlink here")
    stored, err = validate_new_folder(root, "slink", [])
    assert stored is None and "outside" in err


# ------------------------------------------------- failures during the write


def test_concurrent_modification_aborts_and_keeps_their_change(root, cfgdir, monkeypatch):
    original = _text(root, CONTEXTS[0][1], '["a"]', CONTEXTS[0][2], False)
    path = _write(cfgdir, original)
    real_load = watchcfg.load_config
    changed = (original + "# edited meanwhile\n").encode("utf-8")

    def meddling_load(p):
        result = real_load(p)  # the temp file validates fine...
        path.write_bytes(changed)  # ...then someone edits the real file
        return result

    monkeypatch.setattr(watchcfg, "load_config", meddling_load)
    with pytest.raises(WatchConfigError, match="changed while"):
        add_folder(path, root, "b")
    assert path.read_bytes() == changed
    assert _only_config(cfgdir) == ["config.local.toml"]  # no temp, no .bak


def test_failed_validation_leaves_original_and_no_temp(root, cfgdir, tmp_path):
    missing_root = tmp_path / "gone"
    original = (
        f"onedrive_root = '{missing_root}'\nmailto = 'secret@example.org'\nwatched_folders = []\n"
    )
    path = _write(cfgdir, original)
    with pytest.raises(WatchConfigError) as exc:
        add_folder(path, root, "a")
    assert path.read_bytes() == original.encode("utf-8")
    assert _only_config(cfgdir) == ["config.local.toml"]
    # the message must not leak the root or mailto
    assert "secret" not in str(exc.value) and str(missing_root) not in str(exc.value)


def test_replace_failure_leaves_original_and_no_temp(root, cfgdir, monkeypatch):
    original = _text(root, CONTEXTS[0][1], '["a"]', CONTEXTS[0][2], False)
    path = _write(cfgdir, original)

    def boom(src, dst):
        raise PermissionError("locked")

    monkeypatch.setattr(watchcfg.os, "replace", boom)
    with pytest.raises(WatchConfigError):
        add_folder(path, root, "b")
    assert path.read_bytes() == original.encode("utf-8")
    assert [n for n in os.listdir(cfgdir) if n.endswith(".tmp")] == []


def test_wrong_edit_is_caught_by_the_verifier(root, cfgdir, monkeypatch):
    original = _text(root, CONTEXTS[0][1], '["a"]', CONTEXTS[0][2], False)
    path = _write(cfgdir, original)
    monkeypatch.setattr(
        watchcfg, "_edit_array", lambda text, arr, remove, add: text.replace("mailto", "mailx")
    )
    with pytest.raises(WatchConfigError):
        add_folder(path, root, "b")
    assert path.read_bytes() == original.encode("utf-8")
    assert _only_config(cfgdir) == ["config.local.toml"]


# ------------------------------------------------------ unsupported layouts


def _cfg(root: Path, body: str) -> str:
    return f"onedrive_root = '{root}'\nmailto = \"m@example.org\"\n" + body


@pytest.mark.parametrize(
    "body",
    [
        "watched_folders = {a = 1}\n",  # inline table
        "watched_folders.x = 1\n",  # dotted key
        '[t]\nwatched_folders = ["a"]\n',  # only inside a table section
        'watched_folders = ["a"]\nwatched_folders = ["b"]\n',  # duplicate (invalid TOML)
        'watched_folders = [\n  "a", "c",\n]\n',  # several entries on one line
        'watched_folders = [\n  """a""",\n]\n',  # multi-line string element
        'watched_folders = ["a"] # x\nwatched_folders\n',  # broken TOML
        'watched_folders = "a"\n',  # not an array
        "watched_folders = [1, 2]\n",  # not strings
    ],
    ids=[
        "inline-table", "dotted", "in-table", "duplicate", "many-per-line",
        "triple-quoted", "broken", "string", "ints",
    ],
)
def test_unsupported_layout_raises_and_changes_nothing(root, cfgdir, body):
    original = _cfg(root, body)
    path = _write(cfgdir, original)
    with pytest.raises(WatchConfigError):
        add_folder(path, root, "b")
    with pytest.raises(WatchConfigError):
        remove_folder(path, "a")
    assert path.read_bytes() == original.encode("utf-8")
    assert _only_config(cfgdir) == ["config.local.toml"]


def test_non_utf8_and_missing_file(root, cfgdir):
    path = cfgdir / "config.local.toml"
    with pytest.raises(WatchConfigError):
        read_watch_list(path)
    path.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(WatchConfigError):
        add_folder(path, root, "b")


def test_dotted_key_for_other_name_and_inline_tables_elsewhere_are_fine(root, cfgdir):
    body = (
        'meta.watched_folders_note = "x"\n'
        "opts = {watched_folders = [\"q\"], n = 1}\n"
        'watched_folders = ["a"]\n'
    )
    path = _write(cfgdir, _cfg(root, body))
    add_folder(path, root, "b")
    assert path.read_text(encoding="utf-8").endswith('watched_folders = ["a", "b"]\n')
    assert read_watch_list(path) == ["a", "b"]


def test_multiline_string_value_elsewhere_containing_the_key_is_not_matched(root, cfgdir):
    body = (
        'doc = """\nwatched_folders = ["decoy"]\n"""\n'
        "watched_folders = ['a']\n"
    )
    path = _write(cfgdir, _cfg(root, body))
    add_folder(path, root, "b")
    new = path.read_text(encoding="utf-8")
    assert new.startswith(_cfg(root, 'doc = """\nwatched_folders = ["decoy"]\n"""\n'))
    assert new.endswith("watched_folders = ['a', 'b']\n")


# ---------------------------------------------------------- normalize_folder


@pytest.mark.parametrize(
    "text, expected",
    [
        (".", "."),
        ("./", "."),
        ("a", "a"),
        ("a\\b", "a/b"),
        ("a//b/", "a/b"),
        (" a/b ", "a/b"),
        ("./a/./b", "a/b"),
    ],
)
def test_normalize_relative(root, text, expected):
    assert normalize_folder(root, text) == expected


def test_normalize_absolute_inside_root(root):
    assert normalize_folder(root, str(root)) == "."
    assert normalize_folder(root, str(root / "a" / "b")) == "a/b"
    assert normalize_folder(root, str(root).lower() + "\\A") == "A"


@pytest.mark.parametrize("text", ["", " ", "..", "a/../b", "../a", "a:b", "x*", "a\x01"])
def test_normalize_refuses(root, text):
    with pytest.raises(ValueError):
        normalize_folder(root, text)


def test_normalize_refuses_absolute_outside(root, tmp_path):
    with pytest.raises(ValueError, match="outside"):
        normalize_folder(root, str(tmp_path))
    with pytest.raises(ValueError, match="outside"):
        normalize_folder(root, str(root) + "-sibling")


def _short_name(path: Path) -> str | None:
    """The 8.3 short name of ``path``'s last component, or None if the volume has none."""
    if os.name != "nt":
        return None
    import ctypes

    buf = ctypes.create_unicode_buffer(1024)
    if not ctypes.windll.kernel32.GetShortPathNameW(str(path), buf, len(buf)):
        return None
    short = Path(buf.value).name
    return short if short.casefold() != path.name.casefold() else None


def test_junction_inside_the_root_cannot_bypass_duplicate_and_nesting_checks(root, tmp_path):
    """A link inside the root is checked (and stored) as the folder it points to."""
    if not _make_junction(root / "jb", root / "b"):
        pytest.skip("cannot create a junction here")
    assert _make_junction(root / "ja", root / "a")
    assert validate_new_folder(root, "jb", ["b"]) == (None, '"b" is already watched.')
    stored, error = validate_new_folder(root, "ja", ["a/sub"])
    assert stored is None and "contains" in error and '"a/sub"' in error
    stored, error = validate_new_folder(root, "ja/sub", ["a"])
    assert stored is None and 'inside "a"' in error
    assert validate_new_folder(root, "jb", ["a"]) == ("b", None)  # stored as the real folder
    # an existing entry that is itself a link is compared by its target too
    assert validate_new_folder(root, "b", ["jb"])[0] is None


def test_short_8dot3_name_cannot_bypass_duplicate_and_nesting_checks(root):
    """``LONGFO~1`` is the same folder as ``LongFolderName`` on NTFS."""
    long_dir = root / "LongFolderNameForTest"
    (long_dir / "inner").mkdir(parents=True)
    short = _short_name(long_dir)
    if short is None:
        pytest.skip("this volume has no 8.3 short names")
    stored, error = validate_new_folder(root, short, ["LongFolderNameForTest/inner"])
    assert stored is None and "contains" in error
    stored, error = validate_new_folder(root, f"{short}/inner", ["LongFolderNameForTest/inner"])
    assert stored is None and "already watched" in error
    stored, error = validate_new_folder(root, f"{short.lower()}/INNER", ["LongFolderNameForTest"])
    assert stored is None and "inside" in error
    assert validate_new_folder(root, f"{short}/inner", []) == ("LongFolderNameForTest/inner", None)


def test_quote_entry_round_trips_awkward_values():
    for value in ['a"b', "a\\b", "tab\there", "it's", "Ünï", "x\x01y"]:
        for literal in (False, True):
            q = watchcfg.quote_entry(value, literal=literal)
            assert watchcfg._decode_string(q) == value
