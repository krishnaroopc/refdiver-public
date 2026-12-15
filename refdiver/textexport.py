"""Deterministic text export of the database (one JSON file per item).

For committing to a private git repo instead of the binary SQLite file.
Output is byte-stable: sorted keys, stable ordering, UTF-8, LF, trailing
newline, no timestamps, relative paths only, no PDFs.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

from refdiver import db

DEFAULT_EXPORT_DIR = Path("db-export")
_ITEM_FILE = re.compile(r"^item-\d{6,}\.json$")
_ITEM_COLUMNS = (
    "item_type", "title", "year", "journal", "volume", "issue", "pages",
    "doi", "url", "abstract", "status", "suggested_doi", "article_number",
)


def _dump(obj: Any) -> bytes:
    text = json.dumps(obj, sort_keys=True, indent=2, ensure_ascii=False)
    return (text + "\n").encode("utf-8")


def _safe_rel(path: str) -> str:
    """Relative, forward-slash path; refuse anything that looks absolute."""
    if path.startswith(("/", "\\")) or ":" in path or "\\" in path:
        raise ValueError(f"refusing to export non-relative path: {path!r}")
    return path


def build_items(conn: sqlite3.Connection) -> dict[int, dict[str, Any]]:
    """Return ``{item_id: document}`` for every item, in id order."""
    cols = ", ".join(_ITEM_COLUMNS)
    items: dict[int, dict[str, Any]] = {}
    for row in conn.execute(f"SELECT id, {cols} FROM items ORDER BY id"):
        doc: dict[str, Any] = {"id": row[0]}
        doc.update(zip(_ITEM_COLUMNS, row[1:]))
        doc["authors"] = []
        doc["files"] = []
        doc["groups"] = []
        items[row[0]] = doc
    # Only items with hand edits get the key, so other documents stay as they were.
    for item_id, raw in conn.execute("SELECT id, edited_fields FROM items WHERE edited_fields IS NOT NULL"):
        edited = sorted(db.parse_edited_fields(raw))
        if edited:
            items[item_id]["edited_fields"] = edited
    for item_id, family, given in conn.execute(
        "SELECT ia.item_id, a.family, a.given FROM item_authors ia "
        "JOIN authors a ON a.id = ia.author_id ORDER BY ia.item_id, ia.position"
    ):
        items[item_id]["authors"].append({"family": family, "given": given})
    for item_id, rel, name, size, h, cloud in conn.execute(
        "SELECT item_id, rel_path, original_filename, size, content_hash, cloud_only "
        "FROM files WHERE item_id IS NOT NULL ORDER BY item_id, rel_path"
    ):
        items[item_id]["files"].append({
            "rel_path": _safe_rel(rel), "original_filename": name, "size": size,
            "content_hash": h, "cloud_only": bool(cloud),
        })
    for item_id, name in conn.execute(
        "SELECT ig.item_id, g.name FROM item_groups ig "
        "JOIN user_groups g ON g.id = ig.group_id ORDER BY ig.item_id, g.name_key"
    ):
        items[item_id]["groups"].append(name)
    return items


def export_db(conn: sqlite3.Connection, out_dir: Path) -> tuple[int, int]:
    """Write ``item-NNNNNN.json`` files and ``groups.json`` into ``out_dir``.

    Files in ``out_dir`` named like ``item-NNNNNN.json`` that no longer match
    an item are removed; nothing outside ``out_dir`` and no other file inside
    it is touched. Returns ``(written, removed)``.
    """
    out_dir = Path(out_dir)
    if out_dir.exists() and not out_dir.is_dir():
        raise ValueError(f"export target is not a directory: {out_dir}")
    items = build_items(conn)
    groups = [
        r[0] for r in conn.execute("SELECT name FROM user_groups ORDER BY name_key")
    ]
    out_dir.mkdir(parents=True, exist_ok=True)
    wanted: dict[str, bytes] = {f"item-{i:06d}.json": _dump(d) for i, d in items.items()}
    wanted["groups.json"] = _dump({"groups": groups})
    for name, data in wanted.items():
        target = out_dir / name
        if target.is_file() and not target.is_symlink() and target.read_bytes() == data:
            continue
        target.write_bytes(data)
    removed = 0
    for child in out_dir.iterdir():
        if _ITEM_FILE.match(child.name) and child.name not in wanted:
            if child.is_file() or child.is_symlink():
                child.unlink()
                removed += 1
    return len(items), removed


def add_export_db_parser(sub: Any) -> None:
    """Register the ``export-db`` sub-command on an argparse sub-parser group."""
    cmd = sub.add_parser("export-db", help="write a deterministic JSON export of the database")
    cmd.add_argument(
        "out_dir", nargs="?", type=Path, default=None,
        help="output directory (default: ./db-export)",
    )
    cmd.add_argument("--config", type=Path, default=None, help="path to config.local.toml")


def cmd_export_db(args: argparse.Namespace) -> int:
    """Run ``export-db``; returns the exit code (2 for config or path errors)."""
    from refdiver.config import ConfigError, load_config

    out_dir = args.out_dir if args.out_dir is not None else DEFAULT_EXPORT_DIR
    try:
        config = load_config(args.config)
        conn = db.open_db(config.db_path)
        try:
            written, removed = export_db(conn, out_dir)
        finally:
            conn.close()
    except (ConfigError, ValueError, OSError) as exc:
        print(f"refdiver: {exc}", file=sys.stderr)
        return 2
    print(f"exported {written} item(s) to {out_dir}; removed {removed} stale file(s)")
    return 0
