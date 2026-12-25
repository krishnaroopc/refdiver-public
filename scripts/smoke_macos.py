"""Smoke tests for the packaged macOS app (run by the private macOS workflow, or by hand on a Mac).

    python scripts/smoke_macos.py headless            # $SMOKE_EXE = path to refdiver-console
    python scripts/smoke_macos.py window --app dist/refdiver.app --out shots

``headless``: starts the console build with ``--no-window`` on an empty temporary library,
fetches ``/``, then quits it on standard input (exit code 0 expected).

``window``: the real app, started by LaunchServices (``open``) as a user would:

1. first start with no config: the Crossref address dialog must come up (screenshot), then
   the app is stopped;
2. with a config: the window opens (screenshot), ``/`` answers, a PDF dropped into the
   watched folder is recorded, output goes to ``<data>/logs/refdiver.log`` (Finder gives
   the app no terminal), and the Quit Apple Event (what Cmd+Q sends) ends the app
   through its safe quit;
3. with ``--close-action hide``: the window's close button (clicked through System Events)
   hides the window, and the reopen event a Dock click sends (``open -a`` on the running
   app) shows it again. Window visibility comes from Quartz's window list. Without the
   Accessibility permission for the click this step is skipped with a warning.

Everything runs on temporary folders; the real library is never touched. Screenshots
need the Screen Recording permission; without it they are skipped with a warning.
"""

from __future__ import annotations

import argparse
import os
import queue
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

BUNDLE_ID = "org.refdiver.desktop"


def fail(text: str) -> None:
    print(f"FAIL: {text}", flush=True)
    sys.exit(1)


def note(text: str) -> None:
    print(text, flush=True)


def make_library(base: Path, *, config: bool) -> tuple[Path, Path]:
    data, tree = base / "data", base / "tree"
    (tree / "Papers").mkdir(parents=True)
    data.mkdir()
    if config:
        (data / "config.local.toml").write_text(
            f'onedrive_root = "{tree.as_posix()}"\n'
            'watched_folders = ["Papers"]\n',
            encoding="utf-8",
        )
    return data, tree


# -- headless ----------------------------------------------------------------------------------


def headless() -> None:
    exe = os.path.abspath(os.environ["SMOKE_EXE"])
    if not os.path.exists(exe):
        fail(f"missing: {exe}")
    data, _tree = make_library(Path(tempfile.mkdtemp(prefix="refdiver-smoke-")), config=True)
    proc = subprocess.Popen(
        [exe, "desktop", "--no-window", "--data-dir", str(data)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", cwd=str(data),
    )
    lines: queue.Queue[str] = queue.Queue()
    threading.Thread(target=lambda: [lines.put(line) for line in proc.stdout], daemon=True).start()
    seen, port = [], None
    try:
        while port is None:
            try:
                line = lines.get(timeout=90)
            except queue.Empty:
                fail("no 'serving on' line within 90 s:\n" + "".join(seen))
            seen.append(line)
            print(line, end="")
            match = re.search(r"serving on http://127\.0\.0\.1:(\d+)/", line)
            if match:
                port = int(match.group(1))
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=30) as reply:
            if reply.status != 200:
                fail(f"GET / returned {reply.status}")
        note("GET / returned 200")
        proc.stdin.write("quit\n")
        proc.stdin.flush()
        code = proc.wait(timeout=60)
        if code != 0:
            fail(f"exit code {code} after quit")
        note("quit: exit 0")
    finally:
        if proc.poll() is None:
            proc.kill()


# -- window ------------------------------------------------------------------------------------


def screenshot(out: Path, name: str) -> None:
    path = out / f"{name}.png"
    done = subprocess.run(["screencapture", "-x", str(path)], capture_output=True, text=True)
    if done.returncode == 0 and path.is_file():
        note(f"screenshot: {path}")
    else:
        note(f"warning: no screenshot {name} ({done.stderr.strip() or done.returncode})")


def app_pids(app: Path) -> list[int]:
    binary = str(app.resolve() / "Contents" / "MacOS" / "refdiver")
    done = subprocess.run(["pgrep", "-f", binary], capture_output=True, text=True)
    pids = []
    for word in done.stdout.split():
        pid = int(word)
        # pgrep -f matches refdiver-console too; keep the windowed binary only.
        args = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True,
                              text=True).stdout.strip()
        if args.startswith(binary) and not args.startswith(binary + "-console"):
            pids.append(pid)
    return pids


def wait_for(what: str, check, timeout: float, every: float = 1.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = check()
        if value:
            return value
        time.sleep(every)
    fail(f"timed out after {timeout:.0f} s waiting for {what}")


def listening_ports(pid: int) -> list[int]:
    done = subprocess.run(["lsof", "-a", "-p", str(pid), "-iTCP", "-sTCP:LISTEN", "-Fn", "-P", "-n"],
                          capture_output=True, text=True)
    return [int(m) for m in re.findall(r"^n127\.0\.0\.1:(\d+)$", done.stdout, re.M)]


def app_port(pid: int) -> int | None:
    """The web server's port (the single-instance guard listens on loopback too)."""
    for port in listening_ports(pid):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as reply:
                if reply.status == 200 and b"refdiver" in reply.read():
                    return port
        except Exception:
            continue
    return None


def stop(pids: list[int]) -> None:
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def launch(app: Path, data: Path, *extra: str) -> int:
    subprocess.run(["open", "-n", "-a", str(app), "--args", "--data-dir", str(data), *extra],
                   check=True)
    pids = wait_for("the app process", lambda: app_pids(app), 60)
    note(f"app started, pid {pids[0]}")
    return pids[0]


def window_on_screen(pid: int) -> bool:
    """True while ``pid`` has a normal window (layer 0, not the menu-bar icon) on screen."""
    import Quartz

    infos = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
        Quartz.kCGNullWindowID)
    for info in infos or []:
        if info.get("kCGWindowOwnerPID") != pid or info.get("kCGWindowLayer") != 0:
            continue
        bounds = info.get("kCGWindowBounds") or {}
        if bounds.get("Width", 0) >= 300 and bounds.get("Height", 0) >= 200:
            return True
    return False


def dock_reopen(app: Path, out: Path) -> None:
    """Step 3: close hides the window (``--close-action hide``); the Dock's reopen event shows it."""
    data, _ = make_library(Path(tempfile.mkdtemp(prefix="refdiver-dock-")), config=True)
    pid = launch(app, data, "--close-action", "hide")
    try:
        wait_for("the web server", lambda: app_port(pid), 90)
        wait_for("the window on screen", lambda: window_on_screen(pid), 30)
        time.sleep(3)
        click = subprocess.run(
            ["osascript", "-e",
             'tell application "System Events" to tell (first process whose unix id is '
             f'{pid}) to click (first button of window 1 whose subrole is "AXCloseButton")'],
            capture_output=True, text=True, timeout=60)
        if click.returncode != 0:
            note(f"warning: Dock reopen step skipped: could not click the close button "
                 f"({click.stderr.strip() or click.returncode})")
            return
        try:
            wait_for("the window to hide after close", lambda: not window_on_screen(pid), 15)
        except SystemExit:
            screenshot(out, "4-close-did-not-hide")
            raise
        if pid not in app_pids(app):
            fail("closing the window with --close-action hide ended the app")
        note("close hid the window; the app is still running")
        screenshot(out, "4-window-hidden")

        # What a click on the Dock icon sends: LaunchServices finds the running app and
        # sends it the reopen event (no new process without -n).
        subprocess.run(["open", "-a", str(app)], check=True)
        try:
            wait_for("the window to come back after the Dock reopen event",
                     lambda: window_on_screen(pid), 20)
        except SystemExit:
            screenshot(out, "5-reopen-did-not-show")
            show_log(data)
            raise
        if app_pids(app) != [pid]:
            fail(f"the reopen event started another process: {app_pids(app)}")
        note("the Dock reopen event showed the window again")
        time.sleep(2)
        screenshot(out, "5-window-after-dock-reopen")
        text = (data / "logs" / "refdiver.log").read_text(encoding="utf-8", errors="replace")
        shutil.copy2(data / "logs" / "refdiver.log", out / "3-dock.log")
        if "Dock icon will not reopen" in text or "Traceback" in text:
            fail("the Dock handler logged a problem")
    finally:
        stop([pid])


def show_log(data: Path) -> str:
    log = data / "logs" / "refdiver.log"
    text = log.read_text(encoding="utf-8", errors="replace") if log.is_file() else ""
    note(f"--- {log} ({'missing' if not log.is_file() else f'{len(text)} chars'}) ---")
    note(text[-4000:])
    return text


def make_pdf(path: Path) -> None:
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    pdf = canvas.Canvas(str(path), pagesize=A4)
    pdf.setFont("Helvetica-Bold", 18)
    pdf.drawString(72, 760, "A Smoke Test Paper About Widgets")
    pdf.setFont("Helvetica", 11)
    pdf.drawString(72, 730, "A. Author and B. Author")
    pdf.save()


def window(app: Path, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    app = app.resolve()
    if not app.is_dir():
        fail(f"missing: {app}")
    if app_pids(app):
        fail("refdiver is already running; quit it first")

    # 1. First start without a config: it asks nothing, writes one and opens the window.
    data, _ = make_library(Path(tempfile.mkdtemp(prefix="refdiver-first-")), config=False)
    pid = launch(app, data)
    wait_for("the web server after a first start", lambda: app_port(pid), 90)
    time.sleep(8)  # let the window load the page
    screenshot(out, "1-first-start")
    if subprocess.run(["pgrep", "-x", "osascript"], capture_output=True).returncode == 0:
        fail("the first start showed a dialog")
    if "mailto" in (data / "config.local.toml").read_text(encoding="utf-8"):
        fail("the first start wrote a contact address")
    stop([pid])
    if (data / "logs" / "refdiver.log").is_file():
        shutil.copy2(data / "logs" / "refdiver.log", out / "1-first-start.log")
    time.sleep(2)

    # 2. A configured library: window, server, watcher, log file, Quit.
    data, tree = make_library(Path(tempfile.mkdtemp(prefix="refdiver-window-")), config=True)
    pid = launch(app, data)
    port = wait_for("the web server", lambda: app_port(pid), 90)
    note(f"GET / on port {port} returned 200")
    time.sleep(8)  # let the window load the page
    screenshot(out, "2-window")

    make_pdf(tree / "Papers" / "smoke.pdf")
    db_path = data / "refdiver.sqlite"

    def recorded() -> bool:
        if not db_path.is_file():
            return False
        try:
            with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5) as conn:
                return conn.execute(
                    "SELECT 1 FROM files WHERE rel_path = 'Papers/smoke.pdf'").fetchone() is not None
        except sqlite3.Error:
            return False

    wait_for("the watcher to record Papers/smoke.pdf", recorded, 120, every=2)
    note("the watcher recorded Papers/smoke.pdf")
    screenshot(out, "3-window-after-scan")

    # Quit through the Apple Event Cmd+Q sends: pywebview asks the window, which starts the
    # app's safe quit and then closes the window. The app declines the system's own
    # terminate (it quits itself once its work is safe), so the sender is told "User
    # canceled (-128)"; that is expected. Any other error means the event never arrived.
    sent = subprocess.run(["osascript", "-e", f'tell application id "{BUNDLE_ID}" to quit'],
                          capture_output=True, text=True, timeout=120)
    note(f"quit event: exit {sent.returncode} {sent.stderr.strip()}")
    try:
        wait_for("the app to quit", lambda: pid not in app_pids(app), 90)
    except SystemExit:
        screenshot(out, "4-did-not-quit")
        show_log(data)
        stop([pid])
        raise
    note("the app quit")

    text = show_log(data)
    shutil.copy2(data / "logs" / "refdiver.log", out / "2-window.log")
    if not text:
        fail("nothing was written to logs/refdiver.log")
    if "Traceback" in text:
        fail("the log holds a traceback")
    if sent.returncode != 0 and "-128" not in sent.stderr:
        fail("the quit Apple Event was refused")
    if "Shutting down" not in text:
        fail("the server did not shut down through the safe quit")

    # 3. Close to the menu bar, then a Dock click.
    time.sleep(2)
    dock_reopen(app, out)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="mode", required=True)
    sub.add_parser("headless")
    win = sub.add_parser("window")
    win.add_argument("--app", type=Path, default=Path("dist/refdiver.app"))
    win.add_argument("--out", type=Path, default=Path("shots"))
    args = parser.parse_args()
    if sys.platform != "darwin":
        fail("macOS only")
    if args.mode == "headless":
        headless()
    else:
        window(args.app, args.out)


if __name__ == "__main__":
    main()
