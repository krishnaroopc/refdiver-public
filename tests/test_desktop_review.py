"""Regression tests from the review.

Quit while a POST that will start a rename / duplicate batch is still being
planned. ``quit_when_safe`` cannot see the batch yet (its owner is registered
only when ``_execute`` starts), so the launcher stopped the server with a 10 s
join and then exited; the request runs on an AnyIO worker thread that inherits
the server thread's daemon flag, so the exit cut the batch off (ops left
``pending``). The launcher must keep waiting (or ask) while the server is
still answering a request.

With ``--data-dir`` pointed at the repo (the README's "use your existing
library" option), the files the desktop app writes into its data folder must
be git-ignored.
"""

from __future__ import annotations

import http.client
import subprocess
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest

from refdiver import db, desktop, rename
from refdiver.desktop_watch import QuitReport, WatchController
from refdiver.pipeline import run_pipeline
from tests.test_desktop_launcher import (
    QUIT_ORDER,
    FakeGui,
    Fakes,
    FakeServer,
    QueueStdin,
    assert_in_order,
    no_thread_left,  # noqa: F401  (autouse: no thread left behind)
    port_from,
    quit_via_tray,
    wait_for,
)
from tests.test_watcher import DOI_A, META_A, TITLE_A, FakeLookup, make_pdf

REPO = Path(__file__).resolve().parents[1]
WAIT = 20.0


@pytest.fixture
def fakes(tmp_path: Path) -> Fakes:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    return Fakes(data_dir, tmp_path)


class SlowStopServer(FakeServer):
    """``stop`` reports "still running" ``busy`` times before it succeeds."""

    def __init__(self, log: list[str], busy: int) -> None:
        super().__init__(log)
        self.busy = busy

    def stop(self, timeout: float = 10.0) -> bool:
        self.log.append("server.stop")
        if self.busy:
            self.busy -= 1
            return False
        return True


# -- With fakes -------------------------------------------------------------------------


def test_no_window_quit_waits_for_the_server_to_finish_its_requests(fakes: Fakes) -> None:
    fakes.server = SlowStopServer(fakes.log, busy=2)
    assert fakes.run(no_window=True, stdin=QueueStdinWith("quit\n")) == 0
    assert fakes.log.count("server.stop") == 3
    # the guard is released (a new instance may start) only once the server has stopped
    last_stop = max(i for i, entry in enumerate(fakes.log) if entry == "server.stop")
    assert fakes.log.index("guard.release") > last_stop
    assert_in_order(fakes.log, *QUIT_ORDER)


def test_windowed_quit_asks_while_the_server_is_busy_and_keeps_waiting(fakes: Fakes) -> None:
    fakes.server = SlowStopServer(fakes.log, busy=1)
    gui = FakeGui(fakes.log, script=quit_via_tray, confirm_answers=[True])
    assert fakes.run(gui) == 0
    assert fakes.log.count("server.stop") == 2
    assert "keep waiting" in gui.confirms[0]
    assert_in_order(fakes.log, "server.stop", "gui.confirm", "server.stop", "guard.release",
                    "window.destroy")


def test_windowed_quit_anyway_when_the_user_says_no(fakes: Fakes, capsys) -> None:
    fakes.server = SlowStopServer(fakes.log, busy=5)
    gui = FakeGui(fakes.log, script=quit_via_tray, confirm_answers=[False])
    assert fakes.run(gui) == 0
    assert fakes.log.count("server.stop") == 1
    assert_in_order(fakes.log, "server.stop", "gui.confirm", "guard.release", "window.destroy")
    assert "did not stop in time" in capsys.readouterr().err


class QueueStdinWith(QueueStdin):
    def __init__(self, *lines: str) -> None:
        super().__init__()
        for line in lines:
            self.send(line)


# -- Real server, real watcher, real rename route ------------------------------------------------


def _post(port: int, path: str, fields: dict[str, str]) -> tuple[int, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        conn.request("POST", path, body=urlencode(fields), headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": f"http://127.0.0.1:{port}", "Referer": f"http://127.0.0.1:{port}/rename",
            "Sec-Fetch-Site": "same-origin"})
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def test_quit_during_rename_planning_does_not_cut_the_batch_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "OneDrive"
    make_pdf(root / "Papers" / "a.pdf", [TITLE_A, f"doi:{DOI_A}"])
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "config.local.toml").write_text(
        f"onedrive_root = '{root}'\nmailto = 't@example.org'\nwatched_folders = ['Papers']\n",
        encoding="utf-8")
    db_path = data_dir / "refdiver.sqlite"
    conn = db.open_db(db_path)
    try:
        run_pipeline(conn, root, ["Papers"], FakeLookup({DOI_A: META_A}), hydrate=False)
        token = rename.plan_renames(conn, root, rename.DEFAULT_TEMPLATE).token
    finally:
        conn.close()

    # The route's plan takes a while (a big library); quit arrives meanwhile.
    planning = threading.Event()
    real_plan = rename.plan_renames

    def slow_plan(*args: Any, **kwargs: Any) -> Any:
        planning.set()
        time.sleep(1.5)
        return real_plan(*args, **kwargs)

    monkeypatch.setattr(rename, "plan_renames", slow_plan)
    monkeypatch.setattr(desktop, "STOP_TIMEOUT", 0.2)

    def watcher_factory(*args: Any, **kwargs: Any) -> WatchController:
        return WatchController(*args, lookup_factory=lambda c: FakeLookup({}), in_use_window=0.2)

    stdin = QueueStdin()
    result: list[int] = []
    runner = threading.Thread(target=lambda: result.append(desktop.run_desktop(
        data_dir, no_window=True, stdin=stdin, watcher_factory=watcher_factory,
        ready_timeout=20.0, quit_timeout=20.0)))
    runner.start()
    seen = ""

    def have_port() -> bool:
        nonlocal seen
        seen += capsys.readouterr().out
        return port_from(seen) is not None

    assert wait_for(have_port, 30), seen
    port = port_from(seen)
    assert port is not None
    answer: list[tuple[int, bytes]] = []
    poster = threading.Thread(target=lambda: answer.append(_post(port, "/rename/apply", {
        "template": rename.DEFAULT_TEMPLATE, "pattern": "", "ids": "", "token": token,
        "confirm": "yes"})))
    poster.start()
    assert planning.wait(WAIT)
    stdin.send("quit\n")
    runner.join(WAIT)
    assert not runner.is_alive() and result == [0]
    # When run_desktop returns, the process exits: the batch must be finished by then.
    poster_done = not poster.is_alive()
    poster.join(WAIT)  # (let a cut-off request end before the test's teardown)
    assert poster_done, "run_desktop returned while the rename request was still running"
    conn = db.connect(db_path)
    try:
        states = dict(conn.execute(
            "SELECT state, COUNT(*) FROM rename_ops GROUP BY state").fetchall())
    finally:
        conn.close()
    assert states == {"done": 1}
    assert answer and answer[0][0] == 200
    assert (root / "Papers" / "Zed_2021.pdf").exists()


# -- DesktopServer contract the fix relies on (mutations S6, S7) ---------------------------------


def _server_with_app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, app: Any) -> Any:
    from refdiver import desktop_server

    monkeypatch.setattr(desktop_server, "create_app", lambda *a, **k: app)
    return desktop_server.DesktopServer(tmp_path / "lib.sqlite")


def test_wait_ready_is_false_when_the_server_fails_to_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def failing_app(scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            await receive()
            await send({"type": "lifespan.startup.failed", "message": "boom"})

    srv = _server_with_app(monkeypatch, tmp_path, failing_app)
    srv.start()
    try:
        assert srv.wait_ready(10) is False  # the launcher then shows the error page
    finally:
        assert srv.stop(10)


def test_stop_reports_a_request_still_in_flight(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    entered = threading.Event()

    async def slow_app(scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            while True:
                msg = await receive()
                await send({"type": msg["type"] + ".complete"})
                if msg["type"] == "lifespan.shutdown":
                    return
        entered.set()
        await asyncio.sleep(1.5)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"done"})

    srv = _server_with_app(monkeypatch, tmp_path, slow_app)
    port = srv.start()
    assert srv.wait_ready(10)
    answer: list[int] = []

    def get() -> None:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        conn.request("GET", "/slow")
        answer.append(conn.getresponse().status)
        conn.close()

    t = threading.Thread(target=get)
    t.start()
    assert entered.wait(10)
    assert srv.stop(0.2) is False  # still answering: the quit sequence must wait
    assert srv.stop(10) is True
    t.join(10)
    assert answer == [200]


# -- Data-dir files inside the repo are git-ignored --------------------------------------------


@pytest.mark.parametrize("name", [
    "refdiver.lock", "refdiver.port", "logs/refdiver.log", "webview-profile/EBWebView/Local State",
    "refdiver.sqlite-watch.lock",
])
def test_desktop_data_files_in_the_repo_root_are_ignored(name: str) -> None:
    proc = subprocess.run(["git", "check-ignore", "-q", "--no-index", name], cwd=REPO)
    assert proc.returncode == 0, f"{name} would show up in git status"
