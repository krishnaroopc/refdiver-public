"""Command line entry point: ``python -m refdiver scan``."""

from __future__ import annotations

import argparse
import math
import sys
from collections.abc import Sequence
from pathlib import Path

from refdiver import bibtex, citations, db, duplicates, rename, rootchange, textexport
from refdiver import scan as scan_module
from refdiver.backfill import add_backfill_parser, cmd_backfill
from refdiver.config import (
    ConfigError,
    data_dir_argument,
    default_config_path,
    load_config,
    resolve_data_dir,
)
from refdiver.crossref import CrossrefClient
from refdiver.ocr import add_ocr_parser, cmd_ocr
from refdiver.pipeline import format_summary, run_pipeline
from refdiver.retitle import add_retitle_parser, cmd_retitle
from refdiver.watcher import add_watch_parser, cmd_watch
from refdiver.web import DEFAULT_PORT, serve


def _port(text: str) -> int:
    """argparse type: a TCP port, 1-65535."""
    try:
        port = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a whole number: {text!r}") from None
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("must be between 1 and 65535")
    return port


def add_data_dir_option(parser: argparse.ArgumentParser) -> None:
    """Add ``--data-dir`` (also used by the ``desktop`` sub-command)."""
    parser.add_argument(
        "--data-dir", type=data_dir_argument, default=None, metavar="PATH",
        help="folder holding config.local.toml and refdiver.sqlite "
        "(default: the REFDIVER_HOME environment variable, else the repo root; "
        "in the packaged app: %%APPDATA%%\\refdiver on Windows, "
        "~/Library/Application Support/refdiver on macOS, "
        "$XDG_CONFIG_HOME/refdiver or ~/.config/refdiver on Linux)",
    )


def build_parser() -> argparse.ArgumentParser:
    """Argument parser with ``scan`` and ``serve`` (the default) sub-commands."""
    parser = argparse.ArgumentParser(prog="refdiver")
    sub = parser.add_subparsers(dest="command", required=False)
    serve_cmd = sub.add_parser("serve", help="start the web UI on 127.0.0.1 (default)")
    serve_cmd.add_argument("--port", type=_port, default=DEFAULT_PORT, help="default 8765")
    serve_cmd.add_argument(
        "--config", type=Path, default=None, help="path to config.local.toml"
    )
    add_data_dir_option(serve_cmd)
    scan = sub.add_parser(
        "scan", help="scan the watched folders, look up DOIs and add items"
    )
    scan.add_argument(
        "--hydrate",
        action="store_true",
        help="also read cloud-only OneDrive files (downloads them; off by default)",
    )
    scan.add_argument(
        "--limit", type=int, default=None, metavar="N",
        help="with --hydrate: download at most N cloud-only files this run",
    )
    scan.add_argument(
        "--max-mb", type=float, default=None, metavar="MB",
        help="with --hydrate: download at most MB megabytes of cloud-only files this run",
    )
    scan.add_argument(
        "--refree", action="store_true",
        help="with --hydrate: make the downloaded files online-only again afterwards "
        "(attrib +U -P)",
    )
    scan.add_argument(
        "--config", type=Path, default=None, help="path to config.local.toml"
    )
    desktop_cmd = sub.add_parser(
        "desktop", help="open refdiver as a desktop app (window and tray icon)"
    )
    add_data_dir_option(desktop_cmd)
    desktop_cmd.add_argument(
        "--close-action", choices=("hide", "quit"), default="quit",
        help="what the close button does: quit the app (default) or hide it to the tray",
    )
    if sys.platform == "darwin":
        # Mac users expect a minimised window in the Dock; a hidden one is only in the menu bar.
        desktop_cmd.add_argument(
            "--minimize-action", choices=("tray", "taskbar"), default="taskbar",
            help="what minimising the window does: leave it in the Dock (taskbar, default) "
            "or hide it to the menu-bar icon (tray)",
        )
    else:
        desktop_cmd.add_argument(
            "--minimize-action", choices=("tray", "taskbar"), default="tray",
            help="what minimising the window does: hide it to the tray (default) or leave it "
            "on the taskbar",
        )
    desktop_cmd.add_argument(
        "--no-window", action="store_true",
        help="TEST AFFORDANCE (smoke tests): run the server and watcher with no window or "
        "tray, print the URL, quit on a stdin line 'quit' or Ctrl+C",
    )
    bibtex.add_export_bib_parser(sub)
    citations.add_cite_parser(sub)
    rename.add_rename_parser(sub)
    duplicates.add_duplicates_parser(sub)
    textexport.add_export_db_parser(sub)
    add_watch_parser(sub)
    add_ocr_parser(sub)
    add_backfill_parser(sub)
    add_retitle_parser(sub)
    rebase = sub.add_parser(
        "rebase-root",
        help="make a folder that contains the current root the new root (dry run with --dry-run)",
    )
    rebase.add_argument(
        "--new-root", type=Path, required=True, metavar="PATH",
        help="absolute path of an existing folder that contains the current onedrive_root",
    )
    rebase.add_argument(
        "--dry-run", action="store_true",
        help="show what would change (database paths, config lines, undo commands); write nothing",
    )
    rebase.add_argument(
        "--config", type=Path, default=None, help="path to config.local.toml"
    )
    return parser


def cmd_scan(
    hydrate: bool,
    config_path: Path | None,
    *,
    limit: int | None = None,
    max_mb: float | None = None,
    refree: bool = False,
) -> int:
    """Run the pipeline over ``watched_folders``; returns the exit code.

    With ``hydrate``, ``limit`` / ``max_mb`` cap the cloud-only downloads of
    this run (``scan.HydrateBudget``) and ``refree`` makes the downloaded
    files online-only again once the run has processed them.
    """
    if not hydrate and (limit is not None or max_mb is not None or refree):
        print("refdiver: --limit, --max-mb and --refree need --hydrate", file=sys.stderr)
        return 2
    if (limit is not None and limit < 0) or (
        max_mb is not None and not (math.isfinite(max_mb) and max_mb >= 0)
    ):
        print("refdiver: --limit and --max-mb must be non-negative numbers", file=sys.stderr)
        return 2
    try:
        config = load_config(config_path)
    except ConfigError as exc:
        print(f"refdiver: {exc}", file=sys.stderr)
        return 2
    budget: bool | scan_module.HydrateBudget = hydrate
    if hydrate and (limit is not None or max_mb is not None):
        budget = scan_module.HydrateBudget(
            max_files=limit, max_bytes=None if max_mb is None else int(max_mb * 1024 * 1024)
        )
    conn = db.open_db(config.db_path)
    try:
        with CrossrefClient(conn, config.mailto) as client:
            result = run_pipeline(
                conn,
                config.onedrive_root,
                config.watched_folders,
                client,
                hydrate=budget,
                on_file=lambda rel: print(f"processing {rel}"),
            )
    finally:
        conn.close()
    print(format_summary(result))
    if isinstance(budget, scan_module.HydrateBudget):
        print(
            f"downloaded {budget.files_taken} cloud-only file(s), "
            f"{budget.bytes_taken / 1024 / 1024:.1f} MB"
            + ("; budget used up, the rest is left for a later run" if not budget else "")
        )
    failed_refree = 0
    if refree:
        hydrated = list(dict.fromkeys(rel for s in result.scans for rel in s.hydrated))
        for rel in hydrated:
            reason = scan_module.refree(db.from_rel_path(rel, config.onedrive_root))
            if reason is not None:
                failed_refree += 1
                print(f"  could not re-free {rel}: {reason}", file=sys.stderr)
        print(f"re-freed {len(hydrated) - failed_refree} of {len(hydrated)} downloaded file(s)")
    return 1 if result.errors or failed_refree else 0


def cmd_serve(port: int, config_path: Path | None, data_dir: Path | None = None) -> int:
    """Serve the web UI on 127.0.0.1 only; returns the exit code.

    ``data_dir`` (``--data-dir``) beats ``REFDIVER_HOME``; it holds the config
    (unless ``config_path`` is given) and the database.
    """
    folder = resolve_data_dir(data_dir)
    if config_path is None:
        config_path = default_config_path(folder)
    try:
        config = load_config(config_path, data_dir=folder)
    except ConfigError as exc:
        print(f"refdiver: {exc}", file=sys.stderr)
        return 2
    print(f"refdiver: serving on http://127.0.0.1:{port}/")
    serve(config.db_path, port=port, onedrive_root=config.onedrive_root, mailto=config.mailto,
          config_path=config_path)
    return 0


def cmd_rebase_root(args: argparse.Namespace) -> int:
    """Run ``rebase-root``; returns 0 when done (or a dry run), 1 if refused or failed."""
    try:
        run = rootchange.run_rebase(
            args.config if args.config is not None else default_config_path(), args.new_root, dry_run=args.dry_run
        )
    except rootchange.RootChangeError as exc:
        print(f"refdiver: {exc}", file=sys.stderr)
        return 1
    print("\n".join(run.lines))
    return 1 if run.blocked else 0


def main(argv: Sequence[str] | None = None) -> int:
    """Parse arguments and dispatch; returns the process exit code."""
    # Filenames may hold characters the Windows console codepage lacks; never crash printing them.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    args = build_parser().parse_args(argv)
    if args.command == "scan":
        return cmd_scan(args.hydrate, args.config, limit=args.limit, max_mb=args.max_mb,
                        refree=args.refree)
    if args.command == "watch":
        return cmd_watch(args)
    if args.command == "ocr":
        return cmd_ocr(args)
    if args.command == "rebase-root":
        return cmd_rebase_root(args)
    if args.command == "retitle":
        return cmd_retitle(args)
    if args.command == "export-bib":
        return bibtex.cmd_export_bib(args)
    if args.command == "cite":
        return citations.cmd_cite(args)
    if args.command == "export-db":
        return textexport.cmd_export_db(args)
    if args.command == "rename":
        return rename.cmd_rename(args)
    if args.command == "duplicates":
        return duplicates.cmd_duplicates(args)
    if args.command in ("backfill-article-number", "backfill-year"):
        return cmd_backfill(args)
    if args.command == "desktop":
        from refdiver.desktop import cmd_desktop  # lazy: other sub-commands never load it

        return cmd_desktop(args)
    if args.command in (None, "serve"):
        return cmd_serve(getattr(args, "port", DEFAULT_PORT), getattr(args, "config", None),
                         getattr(args, "data_dir", None))
    raise AssertionError(f"Unhandled command: {args.command}")


if __name__ == "__main__":
    sys.exit(main())
