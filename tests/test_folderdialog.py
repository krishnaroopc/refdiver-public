"""The Browse button of /watched: the system folder window and what the page does with it.

No real window is ever opened: ``osascript``, ``zenity`` / ``kdialog`` and the picker itself
are faked. One macOS-only test compiles the AppleScript without running it.
"""

from __future__ import annotations

import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from refdiver import folderdialog, macos, watchcfg
from refdiver.folderdialog import PickerUnavailable, pick_folder
from refdiver.web import create_app

BASE = "http://127.0.0.1:8765"
HX = {"Origin": BASE, "HX-Request": "true"}


class Page:
    """The app on a temp tree with a fake folder window."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "root"
        for name in ("Papers/a", "magnetic", "A&B"):
            (self.root / name).mkdir(parents=True)
        self.config = tmp_path / "config.local.toml"
        self.config.write_text(
            f"onedrive_root = '{self.root}'\nmailto = \"tester@example.org\"\n"
            "watched_folders = [\"magnetic\"]\n", encoding="utf-8")
        self.starts: list[Path] = []
        self.answer: Any = None
        self.client = TestClient(
            create_app(tmp_path / "lib.sqlite", self.root, None, config_path=self.config,
                       folder_picker=self.pick), base_url=BASE)

    def pick(self, start: Path) -> str | None:
        self.starts.append(start)
        answer = self.answer() if callable(self.answer) else self.answer
        if isinstance(answer, Exception):
            raise answer
        return answer

    def post(self, folder: str = "") -> Any:
        return self.client.post("/watched/pick", data={"folder": folder}, headers=HX)


@pytest.fixture
def page(tmp_path: Path) -> Page:
    return Page(tmp_path)


# -- the page ---------------------------------------------------------------------------------


def test_page_has_a_browse_button_and_no_in_page_folder_list(page: Page) -> None:
    html = page.client.get("/watched").text
    assert 'hx-post="/watched/pick"' in html and "Browse&hellip;" in html
    assert "/watched/browse" not in html


def test_choice_fills_the_box_and_adds_nothing(page: Page) -> None:
    before = page.config.read_bytes()
    page.answer = str(page.root / "Papers" / "a")
    resp = page.post()
    assert resp.status_code == 200 and 'value="Papers/a"' in resp.text
    assert "error" not in resp.text
    assert page.starts == [page.root]  # the window starts at the root
    assert page.config.read_bytes() == before


def test_choice_is_escaped(page: Page) -> None:
    page.answer = str(page.root / "A&B")
    assert 'value="A&amp;B"' in page.post().text


def test_cancel_changes_nothing(page: Page) -> None:
    resp = page.post("typed")
    assert resp.status_code == 204 and resp.text == ""  # htmx does not swap a 204


@pytest.mark.parametrize("chosen,reason", [
    ("magnetic", "already watched"), (".", "root folder"), ("..", "outside the OneDrive root"),
])
def test_refused_choice_says_why_and_keeps_the_typed_text(page: Page, chosen: str, reason: str) -> None:
    page.answer = str((page.root / chosen).resolve())
    resp = page.post("typed")
    assert resp.status_code == 400 and reason in resp.text
    assert 'value="typed"' in resp.text


def test_without_a_folder_window_the_folder_list_is_shown(page: Page) -> None:
    page.answer = PickerUnavailable("none")
    resp = page.post()
    assert resp.status_code == 200 and resp.headers["HX-Retarget"] == "#watched-browse"
    assert "Papers" in resp.text and 'hx-post="/watched/add"' in resp.text


def test_only_one_folder_window_at_a_time(page: Page) -> None:
    opened, close = threading.Event(), threading.Event()

    def wait() -> None:
        opened.set()
        assert close.wait(10)

    page.answer = wait
    first: list[Any] = []
    worker = threading.Thread(target=lambda: first.append(page.post()))
    worker.start()
    try:
        assert opened.wait(10)
        second = page.post("typed")
        assert second.status_code == 409 and "already open" in second.text
    finally:
        close.set()
        worker.join(10)
    assert first[0].status_code == 204 and len(page.starts) == 1
    page.answer = None
    assert page.post().status_code == 204  # free again


@pytest.mark.parametrize("headers", [{}, {"Origin": "http://attacker.example"}])
def test_another_site_cannot_open_the_window(page: Page, headers: dict[str, str]) -> None:
    assert page.client.post("/watched/pick", headers=headers).status_code == 403
    assert page.client.get("/watched/pick").status_code == 405
    assert page.starts == []


def test_unconfigured_server_opens_no_window(tmp_path: Path) -> None:
    def boom(start: Path) -> str | None:
        raise AssertionError("opened a window")

    client = TestClient(create_app(tmp_path / "x.sqlite", folder_picker=boom), base_url=BASE)
    assert client.post("/watched/pick", headers=HX).status_code == 503


# -- macOS ------------------------------------------------------------------------------------


def _answer(monkeypatch: pytest.MonkeyPatch, code: int, out: str = "", err: str = "") -> list[list[str]]:
    calls: list[list[str]] = []

    def run(argv: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        return subprocess.CompletedProcess(list(argv), code, out, err)

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(macos, "_run", run)
    return calls


def test_macos_choice(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _answer(monkeypatch, 0, "/Users/me/My \"Papers\"/\n")
    assert pick_folder(Path("start")) == '/Users/me/My "Papers"'
    assert calls[0][3:] == [folderdialog.TITLE, "start"]  # argv items, not script text


def test_macos_cancel_and_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    _answer(monkeypatch, 1, err="execution error: User canceled. (-128)\n")
    assert pick_folder(Path("start")) is None
    _answer(monkeypatch, 1, err="execution error: no window server\n")
    with pytest.raises(PickerUnavailable):
        pick_folder(Path("start"))


@pytest.mark.skipif(sys.platform != "darwin", reason="needs osacompile (macOS)")
def test_macos_script_compiles(tmp_path: Path) -> None:
    done = subprocess.run(
        ["/usr/bin/osacompile", "-o", str(tmp_path / "x.scpt"), "-e", macos._CHOOSE_FOLDER],
        capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


# -- Linux ------------------------------------------------------------------------------------


def _linux(monkeypatch: pytest.MonkeyPatch, installed: dict[str, tuple[int, str]]) -> list[list[str]]:
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        code, out = installed[argv[0]]
        return subprocess.CompletedProcess(argv, code, out, "")

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(folderdialog.shutil, "which", lambda name: name if name in installed else None)
    monkeypatch.setattr(folderdialog.subprocess, "run", run)
    return calls


@pytest.mark.parametrize("tool", ["zenity", "kdialog"])
def test_linux_choice_and_cancel(monkeypatch: pytest.MonkeyPatch, tool: str) -> None:
    calls = _linux(monkeypatch, {tool: (0, "/home/me/Papers\n")})
    assert pick_folder(Path("start")) == "/home/me/Papers"
    assert [c[0] for c in calls] == [tool]
    _linux(monkeypatch, {tool: (1, "")})
    assert pick_folder(Path("start")) is None


def test_linux_broken_zenity_falls_through_to_kdialog(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _linux(monkeypatch, {"zenity": (127, ""), "kdialog": (0, "/x\n")})
    assert pick_folder(Path("start")) == "/x" and len(calls) == 2


def test_linux_without_a_program_or_a_display(monkeypatch: pytest.MonkeyPatch) -> None:
    _linux(monkeypatch, {})
    with pytest.raises(PickerUnavailable):
        pick_folder(Path("start"))
    calls = _linux(monkeypatch, {"zenity": (0, "/x\n")})
    monkeypatch.delenv("DISPLAY")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    with pytest.raises(PickerUnavailable):
        pick_folder(Path("start"))
    assert calls == []


# -- Windows ----------------------------------------------------------------------------------


def test_windows_failure_is_reported_as_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(start: Path) -> str | None:
        raise OSError("HRESULT 0x80040154")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(folderdialog, "_pick_windows", broken)
    with pytest.raises(PickerUnavailable, match="80040154"):
        pick_folder(Path("start"))


def test_picked_paths_and_typed_paths_share_one_validation(page: Page) -> None:
    stored, problem = watchcfg.validate_new_folder(page.root, str(page.root / "Papers"), ["magnetic"])
    assert (stored, problem) == ("Papers", None)
