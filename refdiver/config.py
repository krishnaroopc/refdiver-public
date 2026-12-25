"""Load the local, gitignored configuration from ``config.local.toml``."""

from __future__ import annotations

import argparse
import logging
import os
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

# The source checkout. Only ever the data folder when running from source;
# a frozen (PyInstaller) build's modules live in the bundle, never use that.
_SOURCE_ROOT = Path(__file__).resolve().parent.parent
HOME_ENV = "REFDIVER_HOME"
CONFIG_NAME = "config.local.toml"
DB_NAME = "refdiver.sqlite"


def is_frozen() -> bool:
    """True when running from a PyInstaller (or similar) bundle."""
    return bool(getattr(sys, "frozen", False))


def default_data_dir() -> Path:
    """The data folder when neither ``--data-dir`` nor ``REFDIVER_HOME`` is given.

    From source: the repo root (unchanged). Frozen: ``%APPDATA%\\refdiver`` on
    Windows, ``~/Library/Application Support/refdiver`` on macOS, else
    ``$XDG_CONFIG_HOME/refdiver`` (``~/.config/refdiver`` when unset).
    """
    if not is_frozen():
        return _SOURCE_ROOT
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA", "").strip()
        base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
        base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "refdiver"


def resolve_data_dir(cli_value: str | os.PathLike[str] | None = None) -> Path:
    """The folder holding ``config.local.toml`` and ``refdiver.sqlite``.

    Order: the ``--data-dir`` value, else the ``REFDIVER_HOME`` environment
    variable, else ``default_data_dir()``. Blank values count as unset. The
    result is absolute; the folder need not exist yet.
    """
    raw: str | os.PathLike[str] | None = cli_value
    if raw is None or not str(raw).strip():
        raw = os.environ.get(HOME_ENV, "").strip() or None
    if raw is None:
        return default_data_dir()
    return Path(os.path.abspath(Path(raw).expanduser()))


def default_config_path(data_dir: str | os.PathLike[str] | None = None) -> Path:
    """``<data folder>/config.local.toml`` (``data_dir`` as for ``resolve_data_dir``)."""
    return resolve_data_dir(data_dir) / CONFIG_NAME


def data_dir_argument(text: str) -> Path:
    """argparse ``type`` for ``--data-dir``: a non-blank folder path."""
    if not text.strip():
        raise argparse.ArgumentTypeError("must not be empty")
    return Path(text)


# Import-time defaults (ignore the flag and the environment variable; code that
# must honour them calls ``resolve_data_dir`` / ``load_config`` instead). Under
# a frozen build REPO_ROOT is the data folder, not the bundle.
REPO_ROOT = default_data_dir()
DEFAULT_CONFIG_PATH = REPO_ROOT / CONFIG_NAME
# Local SQLite file; ``*.sqlite`` is gitignored. Override with the optional
# ``db_path`` key (a relative value is resolved against the data folder, which
# from source is the repo root).
DEFAULT_DB_PATH = REPO_ROOT / DB_NAME

logger = logging.getLogger(__name__)

REQUIRED_KEYS = ("onedrive_root", "watched_folders")


class ConfigError(Exception):
    """Raised when the local config file is missing or malformed."""


@dataclass(frozen=True)
class Config:
    """Local settings. Values are never logged."""

    onedrive_root: str
    mailto: str  # optional contact address for Crossref; "" when not given
    watched_folders: list[str]
    db_path: Path = DEFAULT_DB_PATH


def load_config(
    path: Path | None = None, *, data_dir: str | os.PathLike[str] | None = None
) -> Config:
    """Read and validate the local config file.

    Without ``path`` the file is ``config.local.toml`` in the data folder
    (``resolve_data_dir(data_dir)``: ``data_dir``, else ``REFDIVER_HOME``,
    else the repo root, or ``%APPDATA%\\refdiver`` when frozen). The default
    database and a relative ``db_path`` also live in that folder.

    Raises ConfigError if the file is missing, is not valid TOML, lacks a
    required key, has a key of the wrong type, or if ``onedrive_root`` is not
    an absolute path to an existing directory (stored paths are relative to
    it, so a relative root would store wrong paths). An empty
    ``watched_folders`` only logs a warning.
    """
    folder = resolve_data_dir(data_dir)
    config_path = Path(path) if path is not None else folder / CONFIG_NAME
    if not config_path.is_file():
        keys = ", ".join(REQUIRED_KEYS)
        if config_path.parent == _SOURCE_ROOT and not is_frozen():
            hint = f" in the repo root with the keys {keys} (it is gitignored)."
        elif path is None:
            hint = (
                f" in the refdiver data folder {folder} with the keys {keys} "
                f"(use --data-dir or the {HOME_ENV} environment variable to "
                "choose another folder)."
            )
        else:
            hint = f" with the keys {keys}."
        raise ConfigError(f"Config file not found: {config_path}. Create it{hint}")

    try:
        with config_path.open("rb") as handle:
            data = tomllib.load(handle)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Config file {config_path} is not valid TOML: {exc}") from exc

    missing = [key for key in REQUIRED_KEYS if key not in data]
    if missing:
        raise ConfigError(
            f"Config file {config_path} is missing key(s): {', '.join(missing)}"
        )

    for key in ("onedrive_root", "mailto"):
        if not isinstance(data.get(key, ""), str):
            raise ConfigError(f"Config key '{key}' in {config_path} must be a string")

    root = Path(data["onedrive_root"])
    if not root.is_absolute():
        raise ConfigError(
            f"Config key 'onedrive_root' in {config_path} must be an absolute path, "
            f"got {data['onedrive_root']!r}"
        )
    if not root.is_dir():
        raise ConfigError(
            f"Config key 'onedrive_root' in {config_path} is not an existing "
            f"directory: {data['onedrive_root']!r}"
        )

    folders = data["watched_folders"]
    if not isinstance(folders, list) or not all(isinstance(f, str) for f in folders):
        raise ConfigError(
            f"Config key 'watched_folders' in {config_path} must be a list of strings"
        )

    if not folders:
        logger.warning("Config %s: 'watched_folders' is empty; nothing will be scanned", config_path)

    db_path = folder / DB_NAME
    if "db_path" in data:
        if not isinstance(data["db_path"], str) or not data["db_path"].strip():
            raise ConfigError(
                f"Config key 'db_path' in {config_path} must be a non-empty string"
            )
        db_path = Path(data["db_path"])
        if not db_path.is_absolute():
            db_path = folder / db_path

    return Config(
        onedrive_root=data["onedrive_root"],
        mailto=data.get("mailto", ""),
        watched_folders=list(folders),
        db_path=db_path,
    )
