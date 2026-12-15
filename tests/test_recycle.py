"""refdiver.recycle: sending a file to the Recycle Bin, including paths too long for the shell.

The system Recycle Bin is never touched: ``fake_recycle_bin`` (conftest.py)
replaces the OS call and only renames the file into a temp folder. The fake
refuses a path the real shell would refuse (260 characters or more).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from refdiver import recycle
from refdiver.recycle import SHELL_PATH_LIMIT, TrashError

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="MAX_PATH applies to Windows")


@pytest.fixture(autouse=True)
def shell_like_limit(fake_recycle_bin):
    """Make the fake bin refuse what the Windows shell refuses."""
    real = fake_recycle_bin.recycle

    def strict(path: str) -> None:
        if sys.platform == "win32" and len(os.path.abspath(path)) > SHELL_PATH_LIMIT:
            raise TrashError("path too long for the shell")
        real(path)

    recycle._recycle = strict  # undone by the autouse fixture's monkeypatch
    return fake_recycle_bin


def _make(path: Path, data: bytes = b"%PDF x") -> Path:
    os.makedirs(recycle.long_path(str(path.parent)), exist_ok=True)
    with open(recycle.long_path(str(path)), "wb") as fh:
        fh.write(data)
    return path


def _exists(path: Path) -> bool:
    return os.path.lexists(recycle.long_path(str(path)))


def test_short_path_goes_straight_to_the_bin(tmp_path: Path, fake_recycle_bin) -> None:
    f = _make(tmp_path / "paper.pdf")
    recycle.send_to_trash(f, tmp_path)
    assert not _exists(f) and fake_recycle_bin.names() == ["paper.pdf"]
    assert fake_recycle_bin.calls == [str(f)]


def test_missing_file_is_an_error(tmp_path: Path, fake_recycle_bin) -> None:
    with pytest.raises(TrashError, match="not found"):
        recycle.send_to_trash(tmp_path / "nope.pdf", tmp_path)
    assert fake_recycle_bin.calls == []


def test_failure_leaves_the_file_where_it_was(tmp_path: Path, fake_recycle_bin) -> None:
    f = _make(tmp_path / "paper.pdf")
    fake_recycle_bin.fail_with = TrashError("refused")
    with pytest.raises(TrashError, match="refused"):
        recycle.send_to_trash(f, tmp_path)
    assert _exists(f)


def test_a_call_that_leaves_the_file_in_place_is_an_error(tmp_path: Path, monkeypatch) -> None:
    f = _make(tmp_path / "paper.pdf")
    monkeypatch.setattr(recycle, "_recycle", lambda path: None)  # "succeeds" but does nothing
    with pytest.raises(TrashError, match="still in place"):
        recycle.send_to_trash(f, tmp_path)
    assert _exists(f)


def test_long_path_helper_only_changes_long_paths(tmp_path: Path) -> None:
    short = str(tmp_path / "a.pdf")
    assert recycle.long_path(short) == short
    long = str(tmp_path / ("d" * 120) / ("e" * 120) / "a.pdf")
    if sys.platform == "win32":
        assert recycle.long_path(long).startswith("\\\\?\\")
    else:
        assert recycle.long_path(long) == long


@windows_only
def test_long_file_name_is_shortened_in_its_own_folder(tmp_path: Path, fake_recycle_bin) -> None:
    folder = tmp_path / "Papers"
    f = _make(folder / (("A very long title " * 12).rstrip() + ".pdf"))
    assert len(os.path.abspath(f)) > SHELL_PATH_LIMIT
    recycle.send_to_trash(f, tmp_path)
    assert not _exists(f)
    [given] = fake_recycle_bin.calls
    assert len(given) <= SHELL_PATH_LIMIT and Path(given).parent == folder
    [name] = fake_recycle_bin.names()
    assert name.startswith("A very long title") and name.endswith(".pdf") and "~" in name


@windows_only
def test_long_folder_path_goes_through_the_scratch_folder(tmp_path: Path, fake_recycle_bin) -> None:
    scratch = tmp_path / "root"
    scratch.mkdir()
    deep = scratch / ("d" * 90) / ("e" * 90) / ("f" * 90)
    f = _make(deep / "paper with a long name.pdf", b"%PDF deep")
    assert len(os.path.abspath(f.parent)) > SHELL_PATH_LIMIT - 16
    recycle.send_to_trash(f, scratch)
    assert not _exists(f)
    [given] = fake_recycle_bin.calls
    assert len(given) <= SHELL_PATH_LIMIT and Path(given).parent == scratch
    assert len(fake_recycle_bin.names()) == 1


@windows_only
def test_shortened_file_gets_its_name_back_when_recycling_fails(
    tmp_path: Path, fake_recycle_bin
) -> None:
    f = _make(tmp_path / "Papers" / ((("x" * 20 + " ") * 10).rstrip() + ".pdf"))
    before = sorted(os.listdir(recycle.long_path(str(f.parent))))
    fake_recycle_bin.fail_with = TrashError("refused")
    with pytest.raises(TrashError, match="refused"):
        recycle.send_to_trash(f, tmp_path)
    assert sorted(os.listdir(recycle.long_path(str(f.parent)))) == before
    assert _exists(f)


@windows_only
def test_unshortenable_path_is_an_error_and_nothing_moves(tmp_path: Path, fake_recycle_bin) -> None:
    # Neither its own folder nor the scratch folder leaves room for a name.
    deep = tmp_path / ("d" * 120) / ("e" * 120)
    f = _make(deep / "p.pdf")
    scratch = tmp_path / ("s" * 120) / ("t" * 120)
    os.makedirs(recycle.long_path(str(scratch)), exist_ok=True)
    with pytest.raises(TrashError, match="could not be shortened"):
        recycle.send_to_trash(f, scratch)
    assert _exists(f) and fake_recycle_bin.calls == []


def test_short_name_keeps_extension_and_hash() -> None:
    name = recycle._short_name("A" * 100 + ".pdf", 40, "abc123")
    assert len(name) == 40 and name.endswith("~abc123.pdf")
    assert recycle._short_name("x.pdf", 5, "abc123") is None
