"""Frozen-exe smoke test for the desktop app.

Run with the project venv::

    .venv\\Scripts\\python scripts\\smoke_desktop.py [--exe PATH] [--keep]

Default exe: ``dist\\refdiver\\refdiver-console.exe``. The script drives the
exe with ``--no-window`` against a throw-away data dir under the system temp
folder (config, database and a tree with PDFs are all created there) and prints
one PASS / FAIL line per check. Exit 0 = all passed, 1 = a check failed,
2 = the exe does not exist. The windowed ``refdiver.exe`` in the same folder is
then started the same way.

It only touches its temp directory and only looks at process ids it started
(plus their descendants); the real data folder is never used.

The test PDFs hold one nearly blank page (a single "x"), so they contain no DOI
and no usable title: nothing is looked up on the network and the items end up
in the library without a match.
"""

from __future__ import annotations

import argparse
import http.client
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path

from reportlab.pdfgen.canvas import Canvas  # test-time dependency (requirements.txt)

REPO = Path(__file__).resolve().parents[1]
DEFAULT_EXE = REPO / "dist" / "refdiver" / "refdiver-console.exe"
SERVING = re.compile(r"refdiver: serving on http://127\.0\.0\.1:(\d+)/")
LOG_PORT = re.compile(r"http://127\.0\.0\.1:(\d+)")

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, reason: str = "") -> bool:
    """Record and print one check."""
    results.append((name, ok, reason))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({reason})" if reason else ""), flush=True)
    return ok


def wait_for(cond: Callable[[], bool], timeout: float, step: float = 0.25) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if cond():
                return True
        except Exception:
            pass
        time.sleep(step)
    try:
        return bool(cond())
    except Exception:
        return False


def make_pdf(path: Path) -> None:
    """A one-page PDF with a single 'x': no DOI, no title text."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # invariant: no creation date or random id, so equal content gives equal bytes.
    canvas = Canvas(str(path), pagesize=(595, 842), invariant=True)
    canvas.drawString(72, 842 - 72, "x")
    canvas.showPage()
    canvas.save()


def write_config(data: Path, tree: Path, folders: list[str]) -> None:
    items = ", ".join(f'"{f}"' for f in folders)
    (data / "config.local.toml").write_text(
        f'onedrive_root = "{tree.as_posix()}"\n'
        'mailto = "smoke@example.invalid"\n'
        f'watched_folders = [{items}]\n',
        encoding="utf-8",
    )


def make_env(base: Path, name: str) -> tuple[Path, Path]:
    """Create ``<base>/<name>/data`` (config) and ``<base>/<name>/tree/Papers`` (two PDFs)."""
    data = base / name / "data"
    tree = base / name / "tree"
    data.mkdir(parents=True)
    make_pdf(tree / "Papers" / "one.pdf")
    make_pdf(tree / "Papers" / "two.pdf")
    write_config(data, tree, ["Papers"])
    return data, tree


def http_request(port: int, method: str, path: str, headers: dict[str, str] | None = None,
                 body: str = "") -> tuple[int, str]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    try:
        hdrs = dict(headers or {})
        if body:
            hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
        conn.request(method, path, body=body or None, headers=hdrs)
        resp = conn.getresponse()
        return resp.status, resp.read().decode("utf-8", errors="replace")
    finally:
        conn.close()


def descendants(pid: int) -> set[int]:
    """Pids of all descendants of ``pid`` (empty if it cannot be listed)."""
    script = ("Get-CimInstance Win32_Process | ForEach-Object { \"$($_.ProcessId),$($_.ParentProcessId)\" }")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", script],
                             capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    children: dict[int, list[int]] = {}
    for line in out.split():
        try:
            child, parent = (int(x) for x in line.split(","))
        except ValueError:
            continue
        children.setdefault(parent, []).append(child)
    found: set[int] = set()
    todo = [pid]
    while todo:
        for child in children.get(todo.pop(), []):
            if child not in found:
                found.add(child)
                todo.append(child)
    return found


def alive(pid: int) -> bool:
    out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                         capture_output=True, text=True).stdout
    return f'"{pid}"' in out


class Proc:
    """An exe we started, with its output collected on threads."""

    def __init__(self, exe: Path, data: Path, capture: bool = True) -> None:
        self.popen = subprocess.Popen(
            [str(exe), "desktop", "--no-window", "--data-dir", str(data)] if exe.name.endswith(
                "console.exe") else [str(exe), "--no-window", "--data-dir", str(data)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
            stderr=subprocess.PIPE if capture else subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", cwd=str(data),
        )
        self.pid = self.popen.pid
        self.out: list[str] = []
        self.err: list[str] = []
        self.port: int | None = None
        for stream, sink in ((self.popen.stdout, self.out), (self.popen.stderr, self.err)):
            if stream is not None:
                threading.Thread(target=self._pump, args=(stream, sink), daemon=True).start()

    def _pump(self, stream, sink: list[str]) -> None:  # noqa: ANN001
        for line in stream:
            sink.append(line.rstrip("\n"))
            match = SERVING.search(line)
            if match:
                self.port = int(match.group(1))

    def send_quit(self) -> None:
        try:
            assert self.popen.stdin is not None
            self.popen.stdin.write("quit\n")
            self.popen.stdin.flush()
        except (OSError, ValueError):
            pass

    def kill_tree(self) -> None:
        """Last-resort cleanup of what we started (by pid only)."""
        for pid in [self.pid, *descendants(self.pid)]:
            subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)


def db_rows(db: Path, sql: str) -> list[tuple]:
    conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=10)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def run_console(exe: Path, base: Path) -> None:
    data, tree = make_env(base, "console")
    db = data / "refdiver.sqlite"
    proc = Proc(exe, data)
    started: set[int] = {proc.pid}
    try:
        got = wait_for(lambda: proc.port is not None or proc.popen.poll() is not None, 60)
        ok = got and proc.port is not None
        check("startup prints the serving line within 60 s", ok,
              "" if ok else f"exit={proc.popen.poll()} stdout={proc.out[-5:]} stderr={proc.err[-5:]}")
        if not ok:
            return
        port = proc.port
        assert port is not None
        started |= descendants(proc.pid)

        status, page = http_request(port, "GET", "/")
        check("GET / returns 200", status == 200, f"status {status}")

        def two_items() -> bool:
            return db_rows(db, "SELECT COUNT(*) FROM files")[0][0] >= 2

        got2 = wait_for(two_items, 40)
        files = db_rows(db, "SELECT rel_path, item_id FROM files ORDER BY rel_path") if db.exists() else []
        check("startup scan adds both initial PDFs to the DB", got2, f"files={files}")
        status, page = http_request(port, "GET", "/")
        items = db_rows(db, "SELECT id, title, status FROM items") if db.exists() else []
        rows = len(re.findall(r'<tr id="row-\d+"', page))
        check("library page (GET /) lists the two initial papers", status == 200 and rows == 2,
              f"{rows} rows on the page, items in DB: {items}")

        base_url = f"http://127.0.0.1:{port}"
        same = {"Origin": base_url, "Referer": base_url + "/", "Sec-Fetch-Site": "same-origin"}
        status, _ = http_request(port, "POST", "/groups/create", same, "name=SmokeGroup")
        groups = db_rows(db, "SELECT name FROM user_groups")
        check("POST /groups/create with same-origin headers returns 200 and creates the group",
              status == 200 and ("SmokeGroup",) in groups, f"status {status}, groups {groups}")

        evil = {"Origin": "http://evil.example", "Referer": "http://evil.example/",
                "Sec-Fetch-Site": "cross-site"}
        status, _ = http_request(port, "POST", "/groups/create", evil, "name=EvilGroup")
        groups = db_rows(db, "SELECT name FROM user_groups")
        check("POST /groups/create with a foreign Origin returns 403 and creates nothing",
              status == 403 and ("EvilGroup",) not in groups, f"status {status}, groups {groups}")
        status, _ = http_request(port, "POST", "/groups/create",
                                 {"Origin": "http://evil.example"}, "name=EvilGroup2")
        check("POST with only a foreign Origin (no Sec-Fetch-Site) returns 403", status == 403,
              f"status {status}")

        make_pdf(tree / "Papers" / "three.pdf")

        def third() -> bool:
            return db_rows(db, "SELECT COUNT(*) FROM files WHERE rel_path LIKE '%three.pdf'")[0][0] == 1

        added = wait_for(third, 30)
        check("a third PDF copied into the watched folder is added within 30 s", added,
              "" if added else f"files={db_rows(db, 'SELECT rel_path FROM files')}")

        # The watcher follows an edit of the watch list (what the Watched folders page
        # does) without a restart: the new folder is scanned once, then observed.
        make_pdf(tree / "Other" / "four.pdf")
        write_config(data, tree, ["Papers", "Other"])

        def fourth() -> bool:
            return db_rows(db, "SELECT COUNT(*) FROM files WHERE rel_path LIKE '%four.pdf'")[0][0] == 1

        added = wait_for(fourth, 30)
        check("a folder added to the watch list is scanned without a restart (within 30 s)",
              added, "" if added else f"files={db_rows(db, 'SELECT rel_path FROM files')}")
        make_pdf(tree / "Other" / "five.pdf")

        def fifth() -> bool:
            return db_rows(db, "SELECT COUNT(*) FROM files WHERE rel_path LIKE '%five.pdf'")[0][0] == 1

        added = wait_for(fifth, 30)
        check("a PDF dropped into that folder afterwards is added within 30 s (it is observed)",
              added, "" if added else f"files={db_rows(db, 'SELECT rel_path FROM files')}")

        second = subprocess.run(
            [str(exe), "desktop", "--no-window", "--data-dir", str(data)],
            capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL)
        check("second launch exits 0 within 15 s saying it is already running",
              second.returncode == 0 and "already running" in second.stderr,
              f"exit {second.returncode}, stderr {second.stderr.strip()!r}")
        status, _ = http_request(port, "GET", "/")
        servers = [ln for ln in proc.out if SERVING.search(ln)]
        check("after the second launch the first server still answers (one server)",
              status == 200 and len(servers) == 1 and "serving" not in second.stdout,
              f"status {status}, serving lines {len(servers)}, second stdout {second.stdout!r}")

        started |= descendants(proc.pid)
        proc.send_quit()
        try:
            code = proc.popen.wait(30)
        except subprocess.TimeoutExpired:
            code = None
        check("'quit' on stdin makes the process exit 0 within 30 s", code == 0, f"exit {code}")
        left = [p for p in started if alive(p)]
        check("no process started by this script is left running", not left, f"still alive: {left}")

        if db.exists():
            integrity = db_rows(db, "PRAGMA integrity_check")
            check("PRAGMA integrity_check is ok", integrity == [("ok",)], str(integrity))
            pending = {
                "rename_ops pending": "SELECT COUNT(*) FROM rename_ops WHERE state='pending'",
                "dup_ops pending": "SELECT COUNT(*) FROM dup_ops WHERE state='pending'",
                "rename_batches": "SELECT COUNT(*) FROM rename_batches",
                "dup_batches": "SELECT COUNT(*) FROM dup_batches",
            }
            counts: dict[str, int | str] = {}
            for label, sql in pending.items():
                try:
                    counts[label] = db_rows(db, sql)[0][0]
                except sqlite3.Error:
                    counts[label] = "no table"  # created lazily: nothing ever ran
            bad = {k: v for k, v in counts.items() if isinstance(v, int) and v != 0}
            check("no pending or leftover rename/duplicate batch", not bad, json.dumps(counts))
        else:
            check("PRAGMA integrity_check is ok", False, "database file missing")
    finally:
        if proc.popen.poll() is None:
            proc.kill_tree()


def run_windowed(exe: Path, base: Path) -> None:
    if not exe.exists():
        check("windowed exe: present", False, f"{exe} not found")
        return
    data, _tree = make_env(base, "windowed")
    log = data / "logs" / "refdiver.log"
    # Output goes to pipes we own: with inherited std handles the windowed exe does
    # not take the "no stdout" path (log file), but it does print the serving line,
    # which gives the port. The log file is only inspected if it appears.
    proc = Proc(exe, data)
    started = {proc.pid}
    try:
        wait_for(lambda: proc.port is not None or proc.popen.poll() is not None, 60)
        started |= descendants(proc.pid)
        alive_now = proc.popen.poll() is None
        log_text = log.read_text(encoding="utf-8", errors="replace") if log.exists() else ""
        text = " | ".join(proc.err) + log_text
        check("windowed exe starts and prints its serving line, no traceback",
              alive_now and proc.port is not None and "Traceback" not in text,
              f"alive={alive_now}, port={proc.port}, stderr/log tail={text[-300:]!r}")
        if proc.port is not None:
            status, _ = http_request(proc.port, "GET", "/")
            check("windowed exe: GET / returns 200", status == 200, f"status {status}")
        proc.send_quit()
        try:
            code = proc.popen.wait(30)
        except subprocess.TimeoutExpired:
            code = None
        check("windowed exe: 'quit' on stdin ends it with exit 0", code == 0, f"exit {code}")
        left = [p for p in started if alive(p)]
        check("windowed exe: no process left running", not left, f"still alive: {left}")
    finally:
        if proc.popen.poll() is None:
            proc.kill_tree()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--exe", type=Path, default=DEFAULT_EXE,
                        help="the console exe to drive (default: %(default)s)")
    parser.add_argument("--keep", action="store_true", help="keep the temp directory")
    args = parser.parse_args(argv)
    exe: Path = args.exe.resolve()
    if not exe.exists():
        print(f"smoke_desktop: exe not found: {exe} (build it with build_desktop.ps1)",
              file=sys.stderr)
        return 2
    check("exe exists", True, str(exe))

    base = Path(tempfile.mkdtemp(prefix="refdiver-smoke-"))
    print(f"temp dir: {base}", flush=True)
    try:
        run_console(exe, base)
        run_windowed(exe.with_name("refdiver.exe"), base)
    finally:
        if args.keep:
            print(f"kept {base}")
        else:
            shutil.rmtree(base, ignore_errors=True)
    failed = [name for name, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
