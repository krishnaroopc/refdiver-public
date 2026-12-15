"""open_ui.startfile_opener picks the right opener per platform.

``sys.platform``, ``subprocess.Popen`` and ``os.startfile`` are faked: nothing
here starts a real program.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from refdiver import db, open_ui
from refdiver.web import create_app

BASE = "http://127.0.0.1:8765"
GOOD = {"Origin": BASE}


class FakePopen:
    """Records every ``subprocess.Popen`` call instead of starting a process."""

    def __init__(self, error: Exception | None = None) -> None:
        self.calls: list[tuple[list[str], dict]] = []
        self.error = error

    def __call__(self, args, **kwargs):
        self.calls.append((args, kwargs))
        if self.error is not None:
            raise self.error
        return self

    def wait(self, *a, **k):  # pragma: no cover - must never be reached
        raise AssertionError("the opener must not wait for the program")

    communicate = wait


@pytest.fixture
def popen(monkeypatch: pytest.MonkeyPatch) -> FakePopen:
    fake = FakePopen()
    monkeypatch.setattr(subprocess, "Popen", fake)
    return fake


@pytest.fixture
def startfile(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    monkeypatch.setattr(os, "startfile", calls.append, raising=False)
    return calls


def set_platform(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setattr(sys, "platform", name)


def test_windows_uses_startfile_and_no_subprocess(monkeypatch, popen, startfile):
    set_platform(monkeypatch, "win32")
    open_ui.startfile_opener(r"C:\root\a b\é.pdf")
    assert startfile == [r"C:\root\a b\é.pdf"]
    assert popen.calls == []


def test_windows_without_startfile_raises_the_old_error(monkeypatch, popen):
    set_platform(monkeypatch, "win32")
    monkeypatch.delattr(os, "startfile", raising=False)
    with pytest.raises(OSError, match="only supported on Windows"):
        open_ui.startfile_opener(r"C:\root\a.pdf")
    assert popen.calls == []


@pytest.mark.parametrize(
    ("platform", "command"),
    [("darwin", "open"), ("linux", "xdg-open"), ("freebsd14", "xdg-open")],
)
def test_posix_runs_command_with_one_argument(monkeypatch, popen, startfile, platform, command):
    set_platform(monkeypatch, platform)
    path = "/home/u/My Papers/Müller — 论文 (1).pdf"
    open_ui.startfile_opener(path)
    assert startfile == []
    assert len(popen.calls) == 1
    argv, kwargs = popen.calls[0]
    assert argv == [command, path]  # a list: no shell, the path stays one argument
    assert "shell" not in kwargs or kwargs["shell"] is False
    assert kwargs["stdout"] is subprocess.DEVNULL
    assert kwargs["stderr"] is subprocess.DEVNULL
    assert kwargs.get("stdin") is subprocess.DEVNULL


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_leading_dash_path_is_not_an_option(monkeypatch, popen, platform):
    set_platform(monkeypatch, platform)
    open_ui.startfile_opener("-evil.pdf")
    argv, _ = popen.calls[0]
    assert len(argv) == 2
    assert not argv[1].startswith("-")
    assert argv[1] == os.path.join(".", "-evil.pdf")
    # An ordinary path is passed through unchanged.
    open_ui.startfile_opener("/a-b/-c.pdf")
    assert popen.calls[1][0][1] == "/a-b/-c.pdf"


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_missing_command_raises_oserror_with_clear_message(monkeypatch, platform):
    set_platform(monkeypatch, platform)
    command = "open" if platform == "darwin" else "xdg-open"
    monkeypatch.setattr(subprocess, "Popen", FakePopen(FileNotFoundError(2, "No such file")))
    with pytest.raises(OSError, match=f"'{command}' was not found") as info:
        open_ui.startfile_opener("/x/a.pdf")
    assert "Errno" not in str(info.value)


# ---- through the routes -------------------------------------------------------


@pytest.fixture
def app_env(tmp_path: Path):
    root = tmp_path / "root"
    (root / "sub dir").mkdir(parents=True)
    (root / "sub dir" / "é a.pdf").write_bytes(b"%PDF a")
    (root / "sub dir" / "note.txt").write_bytes(b"text")
    db_path = tmp_path / "lib.sqlite"
    conn = db.open_db(db_path)
    with conn:
        ids = {
            "pdf": db.insert_item(conn, title="Pdf"),
            "txt": db.insert_item(conn, title="Txt"),
        }
        db.insert_file(conn, rel_path="sub dir/é a.pdf", size=6, mtime_ns=1, item_id=ids["pdf"])
        db.insert_file(conn, rel_path="sub dir/note.txt", size=4, mtime_ns=1, item_id=ids["txt"])
    conn.close()
    # No opener injected: the real startfile_opener runs (with faked internals).
    client = TestClient(create_app(db_path, root), base_url=BASE)
    return client, root, ids


def test_routes_open_via_xdg_open_on_linux(monkeypatch, popen, app_env):
    set_platform(monkeypatch, "linux")
    client, root, ids = app_env
    r = client.post("/open", data={"item_id": str(ids["pdf"])}, headers=GOOD)
    assert r.status_code == 200
    r = client.post("/open-folder", data={"item_id": str(ids["pdf"])}, headers=GOOD)
    assert r.status_code == 200
    file_argv, folder_argv = popen.calls[0][0], popen.calls[1][0]
    assert file_argv == ["xdg-open", str((root / "sub dir" / "é a.pdf").resolve())]
    assert folder_argv == ["xdg-open", str((root / "sub dir").resolve())]


def test_routes_open_via_open_on_macos(monkeypatch, popen, app_env):
    set_platform(monkeypatch, "darwin")
    client, root, ids = app_env
    r = client.post("/open", data={"item_id": str(ids["pdf"])}, headers=GOOD)
    assert r.status_code == 200
    assert popen.calls[0][0] == ["open", str((root / "sub dir" / "é a.pdf").resolve())]


def test_missing_xdg_open_gives_normal_error_reply(monkeypatch, app_env):
    set_platform(monkeypatch, "linux")
    monkeypatch.setattr(subprocess, "Popen", FakePopen(FileNotFoundError(2, "No such file")))
    client, _, ids = app_env
    for route in ("/open", "/open-folder"):
        r = client.post(route, data={"item_id": str(ids["pdf"])}, headers=GOOD)
        assert r.status_code == 502
        assert "xdg-open&#39; was not found" in r.text  # the reply HTML-escapes the quote
        assert r.text.startswith("<span>") and "Traceback" not in r.text


def test_pdf_only_rule_unchanged_on_posix(monkeypatch, popen, app_env):
    set_platform(monkeypatch, "linux")
    client, _, ids = app_env
    r = client.post("/open", data={"item_id": str(ids["txt"])}, headers=GOOD)
    assert r.status_code == 403
    assert "Only PDF files" in r.text
    assert popen.calls == []


def test_windows_routes_still_use_startfile(monkeypatch, popen, startfile, app_env):
    set_platform(monkeypatch, "win32")
    client, root, ids = app_env
    r = client.post("/open", data={"item_id": str(ids["pdf"])}, headers=GOOD)
    assert r.status_code == 200
    assert startfile == [str((root / "sub dir" / "é a.pdf").resolve())]
    assert popen.calls == []
