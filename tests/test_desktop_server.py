"""Tests for the desktop server runner (temp DB only, real loopback sockets)."""

from __future__ import annotations

import http.client
import socket
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from refdiver import db, duplicates
from refdiver.desktop_server import DesktopServer


def _request(port: int, method: str, path: str, headers: dict[str, str] | None = None,
             body: bytes | None = None) -> tuple[int, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def _port_open(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
    except OSError:
        return False
    return True


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "t.sqlite"
    conn = db.open_db(path)
    with conn:
        db.insert_item(conn, title="Desktop runner paper", year=2026, journal="J. Test",
                       status="matched", authors=[("Doe", "Jane")])
    conn.close()
    return path


@pytest.fixture
def make_server(db_path: Path) -> Iterator[Callable[..., DesktopServer]]:
    """Build (not start) runners; every one is stopped at teardown."""
    made: list[DesktopServer] = []

    def make(path: Path | None = None, **kwargs) -> DesktopServer:
        srv = DesktopServer(path or db_path, **kwargs)
        made.append(srv)
        return srv

    yield make
    for srv in made:
        assert srv.stop(timeout=10)


def _started(srv: DesktopServer) -> int:
    port = srv.start()
    assert srv.wait_ready(10), srv.error
    return port


def test_get_index_answers_on_returned_port(make_server) -> None:
    srv = make_server()
    port = _started(srv)
    assert port == srv.port and port > 0
    status, body = _request(port, "GET", "/")
    assert status == 200
    assert b"Desktop runner paper" in body


def test_binds_loopback_only(make_server) -> None:
    srv = make_server()
    _started(srv)
    assert srv._sock is not None
    assert srv._sock.getsockname()[0] == "127.0.0.1"


def test_post_origin_check_on_dynamic_port(make_server) -> None:
    srv = make_server()
    port = _started(srv)
    form = {"Content-Type": "application/x-www-form-urlencoded"}
    body = b"name=Runner+group"

    ok, _ = _request(port, "POST", "/groups/create",
                     {**form, "Origin": f"http://127.0.0.1:{port}"}, body)
    assert ok == 200
    # Same host, wrong port: the Origin must equal http://<Host>.
    for origin in (f"http://127.0.0.1:{port + 1}", "http://evil.example"):
        bad, _ = _request(port, "POST", "/groups/create", {**form, "Origin": origin}, body)
        assert bad == 403
    no_origin, _ = _request(port, "POST", "/groups/create", form, body)
    assert no_origin == 403

    conn = db.connect(srv._db_path)
    try:
        assert [g["name"] for g in db.list_groups(conn)] == ["Runner group"]
    finally:
        conn.close()


def test_stop_returns_and_closes_port(make_server) -> None:
    srv = make_server()
    port = _started(srv)
    assert _port_open(port)
    thread = srv._thread
    assert thread is not None
    assert srv.stop(timeout=10) is True
    assert not thread.is_alive()
    assert not _port_open(port)
    assert srv.stop() is True  # idempotent


def test_two_runners_get_different_ports(make_server) -> None:
    a, b = make_server(), make_server()
    port_a, port_b = _started(a), _started(b)
    assert port_a != port_b
    assert _request(port_a, "GET", "/")[0] == 200
    assert _request(port_b, "GET", "/")[0] == 200


def test_reconciliation_runs_once_at_start(make_server, monkeypatch, tmp_path: Path) -> None:
    calls: list[object] = []
    monkeypatch.setattr(duplicates, "recover_on_startup",
                        lambda conn, root, *a, **k: calls.append(root) or [])
    root = tmp_path / "root"
    root.mkdir()
    srv = make_server(onedrive_root=root)
    assert calls == []  # constructing does nothing
    _started(srv)
    _request(srv.port, "GET", "/")
    assert calls == [root]
    srv.stop()
    assert calls == [root]


def test_new_database_message(make_server, tmp_path: Path, capsys) -> None:
    srv = make_server(tmp_path / "does-not-exist-yet.sqlite")
    _started(srv)
    assert "no database at" in capsys.readouterr().out


def test_existing_database_prints_no_message(make_server, capsys) -> None:
    _started(make_server())
    assert "no database at" not in capsys.readouterr().out


def test_start_twice_is_an_error(make_server) -> None:
    srv = make_server()
    _started(srv)
    with pytest.raises(RuntimeError):
        srv.start()


def test_wait_ready_before_start_is_an_error(make_server) -> None:
    with pytest.raises(RuntimeError):
        make_server().wait_ready(0.1)


def test_stop_without_start_is_a_noop(make_server) -> None:
    assert make_server().stop() is True


def test_no_server_thread_left_after_stop(make_server) -> None:
    srv = make_server()
    _started(srv)
    srv.stop()
    assert not [t for t in threading.enumerate() if t.name == "refdiver-server"]
