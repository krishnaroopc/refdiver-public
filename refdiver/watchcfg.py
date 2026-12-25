"""Read and edit the ``watched_folders`` list in ``config.local.toml``.

No web code. The config file also holds the user's ``mailto`` and the OneDrive
root, so it is edited as TEXT: only the ``watched_folders`` array is
rewritten and every other byte (comments, key order, CRLF line endings, the
final newline) is kept. There is no TOML writer library; a small tokenizer
that understands TOML strings, comments and multi-line arrays locates the
array. If the layout is not understood the edit is refused and nothing
changes.

The write is safe in this order: the new text is checked with ``tomllib``
(every other key must be unchanged), written to a temp file in the same
directory and validated with the real ``load_config``; then the file is
re-read and its hash compared with the one taken at the start (refuse if it
changed meanwhile); the old bytes are copied to ``<file>.bak``; finally
``os.replace``. Error messages never include the config text, ``mailto`` or
the root path.

Stored folder form: path relative to the OneDrive root, forward slashes,
``"."`` for the root itself (same as ``scan`` / ``db.to_rel_path``).
Case-insensitive on Windows: duplicate and nesting checks use ``casefold``.
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from . import db
from .config import ConfigError, load_config

KEY = "watched_folders"


class WatchConfigError(Exception):
    """The config file could not be read, understood or safely rewritten."""


class FolderRefusedError(WatchConfigError):
    """A folder was refused (invalid, duplicate, nested, not in the list)."""


# ---------------------------------------------------------------- tokenizer


class _LayoutError(Exception):
    """Internal: the text is not in a layout the tokenizer handles."""


@dataclass
class _Entry:
    start: int
    end: int
    value: str
    comma: int | None = None  # index of the comma that follows, if any


@dataclass
class _Array:
    open: int
    close: int
    entries: list[_Entry] = field(default_factory=list)


_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")


def _skip_blank(text: str, i: int, newlines: bool = True) -> int:
    """Skip whitespace and comments (newlines too when ``newlines``)."""
    n = len(text)
    ws = " \t\r\n" if newlines else " \t\r"
    while i < n:
        c = text[i]
        if c in ws:
            i += 1
        elif c == "#":
            while i < n and text[i] != "\n":
                i += 1
        else:
            break
    return i


def _scan_string(text: str, i: int) -> int:
    """Return the index just after the TOML string that starts at ``i``."""
    n = len(text)
    quote = text[i]
    if text.startswith(quote * 3, i):
        j = i + 3
        while j < n:
            if quote == '"' and text[j] == "\\":
                j += 2
                continue
            if text[j] == quote:
                run = 1
                while j + run < n and text[j + run] == quote:
                    run += 1
                if run >= 3:
                    return j + min(run, 5)
                j += run
                continue
            j += 1
        raise _LayoutError("unterminated string")
    j = i + 1
    while j < n:
        c = text[j]
        if quote == '"' and c == "\\":
            j += 2
        elif c == quote:
            return j + 1
        elif c == "\n":
            break
        else:
            j += 1
    raise _LayoutError("unterminated string")


def _decode_string(raw: str) -> str:
    try:
        value = tomllib.loads("v = " + raw)["v"]
    except tomllib.TOMLDecodeError:
        raise _LayoutError("bad string") from None
    if not isinstance(value, str):
        raise _LayoutError("bad string")
    return value


def _parse_key(text: str, i: int) -> tuple[list[str], int]:
    """Parse a (possibly dotted) key at ``i``; return segments and the index after it."""
    segs: list[str] = []
    n = len(text)
    while True:
        i = _skip_blank(text, i, newlines=False)
        if i >= n:
            raise _LayoutError("bad key")
        if text[i] in "\"'":
            end = _scan_string(text, i)
            if text.startswith(text[i] * 3, i):
                raise _LayoutError("bad key")
            segs.append(_decode_string(text[i:end]))
            i = end
        else:
            m = _BARE_KEY.match(text, i)
            if not m:
                raise _LayoutError("bad key")
            segs.append(m.group())
            i = m.end()
        i = _skip_blank(text, i, newlines=False)
        if i < n and text[i] == ".":
            i += 1
            continue
        return segs, i


def _skip_line(text: str, i: int) -> int:
    """Skip to the end of the current line, honouring strings and comments."""
    n = len(text)
    while i < n:
        c = text[i]
        if c == "\n":
            return i
        if c in "\"'":
            i = _scan_string(text, i)
        elif c == "#":
            while i < n and text[i] != "\n":
                i += 1
        else:
            i += 1
    return i


def _skip_value(text: str, i: int) -> int:
    """Return the index just after the TOML value that starts at ``i``."""
    n = len(text)
    if i >= n:
        raise _LayoutError("missing value")
    c = text[i]
    if c in "\"'":
        return _scan_string(text, i)
    if c == "[":
        j = i + 1
        while True:
            j = _skip_blank(text, j)
            if j >= n:
                raise _LayoutError("unterminated array")
            if text[j] == "]":
                return j + 1
            j = _skip_value(text, j)
            j = _skip_blank(text, j)
            if j < n and text[j] == ",":
                j += 1
            elif j < n and text[j] == "]":
                return j + 1
            else:
                raise _LayoutError("bad array")
    if c == "{":
        j = i + 1
        while True:
            j = _skip_blank(text, j)
            if j >= n:
                raise _LayoutError("unterminated table")
            if text[j] == "}":
                return j + 1
            _, j = _parse_key(text, j)
            j = _skip_blank(text, j)
            if j >= n or text[j] != "=":
                raise _LayoutError("bad inline table")
            j = _skip_blank(text, j + 1)
            j = _skip_value(text, j)
            j = _skip_blank(text, j)
            if j < n and text[j] == ",":
                j += 1
            elif j < n and text[j] == "}":
                return j + 1
            else:
                raise _LayoutError("bad inline table")
    j = i
    while j < n and text[j] not in "\n#,]}":
        j += 1
    while j > i and text[j - 1] in " \t\r":
        j -= 1
    if j == i:
        raise _LayoutError("missing value")
    return j


def _parse_array(text: str, i: int) -> _Array:
    """Parse the ``watched_folders`` array (strings only) starting at ``[``."""
    n = len(text)
    if i >= n or text[i] != "[":
        raise _LayoutError("watched_folders is not a plain array")
    arr = _Array(open=i, close=-1)
    j = i + 1
    while True:
        j = _skip_blank(text, j)
        if j >= n:
            raise _LayoutError("unterminated array")
        if text[j] == "]":
            arr.close = j
            return arr
        if text[j] not in "\"'" or text.startswith(text[j] * 3, j):
            raise _LayoutError("unsupported array element")
        end = _scan_string(text, j)
        entry = _Entry(j, end, _decode_string(text[j:end]))
        arr.entries.append(entry)
        j = _skip_blank(text, end)
        if j < n and text[j] == ",":
            entry.comma = j
            j += 1
        elif j < n and text[j] == "]":
            arr.close = j
            return arr
        else:
            raise _LayoutError("bad array")


def _locate(text: str) -> _Array:
    """Find the top-level ``watched_folders`` array; raise if absent or unclear."""
    n = len(text)
    i = 0
    in_table = False
    found: _Array | None = None
    while True:
        i = _skip_blank(text, i)
        if i >= n:
            break
        if text[i] == "[":
            in_table = True
            i = _skip_line(text, i)
            continue
        segs, i = _parse_key(text, i)
        if i >= n or text[i] != "=":
            raise _LayoutError("bad statement")
        i = _skip_blank(text, i + 1, newlines=False)
        if segs[0] == KEY and not in_table:
            if len(segs) > 1:
                raise _LayoutError("dotted key")
            if found is not None:
                raise _LayoutError("duplicate key")
            found = _parse_array(text, i)
            i = found.close + 1
        else:
            i = _skip_value(text, i)
        i = _skip_blank(text, i, newlines=False)
        if i < n and text[i] != "\n":
            raise _LayoutError("unexpected text after a value")
    if found is None:
        raise _LayoutError("watched_folders not found at the top level")
    return found


# ---------------------------------------------------------------- text edit

_TAIL = re.compile(r"[ \t]*,?[ \t]*(?:#[^\n]*)?")


def _line_start(text: str, i: int) -> int:
    return text.rfind("\n", 0, i) + 1


def _line_end(text: str, i: int) -> int:
    """Index just after the newline ending the line that holds ``i``."""
    nl = text.find("\n", i)
    if nl < 0:
        raise _LayoutError("array on the last line")
    return nl + 1


def _check_one_per_line(text: str, arr: _Array) -> None:
    for e in arr.entries:
        if text[_line_start(text, e.start):e.start].strip(" \t"):
            raise _LayoutError("several entries on one line")
        nl = text.find("\n", e.end)
        if nl < 0 or not _TAIL.fullmatch(text[e.end:nl].rstrip("\r")):
            raise _LayoutError("several entries on one line")
        if e.comma is not None and e.comma > nl:
            raise _LayoutError("comma on another line")


def _newline_style(text: str, near: int) -> str:
    nl = text.find("\n", near)
    if nl < 0:
        nl = text.find("\n")
    return "\r\n" if nl > 0 and text[nl - 1] == "\r" else "\n"


def quote_entry(value: str, *, literal: bool = False) -> str:
    """Return ``value`` as a TOML string (literal style if allowed and safe)."""
    if literal and "'" not in value and all(c >= " " and c != "\x7f" for c in value):
        out = f"'{value}'"
    else:
        parts = []
        for c in value:
            if c == "\\":
                parts.append("\\\\")
            elif c == '"':
                parts.append('\\"')
            elif c == "\n":
                parts.append("\\n")
            elif c == "\t":
                parts.append("\\t")
            elif c < " " or c == "\x7f":
                parts.append(f"\\u{ord(c):04x}")
            else:
                parts.append(c)
        out = '"' + "".join(parts) + '"'
    if _decode_string(out) != value:  # defensive: never emit a different value
        raise _LayoutError("could not quote the folder")
    return out


def _edit_array(text: str, arr: _Array, remove: set[int], add: str | None) -> str:
    """Return ``text`` with the array edited (remove indices, then append ``add``)."""
    entries = arr.entries
    keep = [i for i in range(len(entries)) if i not in remove]
    literal = bool(entries) and all(text[e.start] == "'" for e in entries)
    new_q = quote_entry(add, literal=literal) if add is not None else None
    multiline = "\n" in text[arr.open:arr.close]

    if not multiline:
        n = len(entries)
        trailing_comma = bool(entries) and entries[-1].comma is not None
        if n >= 2:
            sep = text[entries[0].end:entries[1].start]
        else:
            sep = ", "
        if n:
            lead = text[arr.open + 1:entries[0].start]
            tail_from = entries[-1].comma + 1 if trailing_comma else entries[-1].end
            trail = text[tail_from:arr.close]
        else:
            lead = trail = text[arr.open + 1:arr.close]
        raws = [text[entries[i].start:entries[i].end] for i in keep]
        if new_q is not None:
            raws.append(new_q)
        if not raws:
            inner = ""
        else:
            inner = lead + sep.join(raws) + ("," if trailing_comma else "") + trail
        return text[:arr.open + 1] + inner + text[arr.close:]

    # Multi-line: one entry per line, same indentation and trailing-comma habit.
    _check_one_per_line(text, arr)
    edits: list[tuple[int, int, str]] = []  # (start, end, replacement)
    for i in sorted(remove):
        e = entries[i]
        edits.append((_line_start(text, e.start), _line_end(text, e.end), ""))
    last_removed = bool(entries) and (len(entries) - 1) in remove
    last_had_comma = bool(entries) and entries[-1].comma is not None
    if last_removed and not last_had_comma and keep:
        prev = entries[keep[-1]]
        if prev.comma is not None:
            edits.append((prev.comma, prev.comma + 1, ""))
    if new_q is not None:
        if entries:
            last = entries[-1]
            ls = _line_start(text, last.start)
            indent = text[ls:last.start]
            nl = _newline_style(text, last.end)
            at = _line_end(text, last.end)
            if not last_had_comma:
                edits.append((last.end, last.end, ","))
            comma = "," if last_had_comma else ""
            edits.append((at, at, f"{indent}{new_q}{comma}{nl}"))
        else:
            cls = _line_start(text, arr.close)
            if text[cls:arr.close].strip(" \t"):
                raise _LayoutError("closing bracket shares a line")
            indent = text[cls:arr.close] + "  "
            nl = _newline_style(text, arr.open)
            edits.append((cls, cls, f"{indent}{new_q},{nl}"))
    # Apply from the end so earlier offsets stay valid; insertions at the same
    # spot as a deletion's start sort after it (deletions first).
    for start, end, repl in sorted(edits, key=lambda t: (t[0], t[1]), reverse=True):
        text = text[:start] + repl + text[end:]
    return text


# ------------------------------------------------------------ file handling


def backup_path(config_path: str | Path) -> Path:
    """Where the previous config bytes are copied before each edit."""
    p = Path(config_path)
    return p.with_name(p.name + ".bak")


def _parse_config_text(text: str) -> dict:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        raise WatchConfigError("The config file is not valid TOML; nothing was changed.") from None


def _list_from_data(data: dict) -> list[str]:
    value = data.get(KEY)
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise WatchConfigError(
            "The config file has no 'watched_folders' list of strings; nothing was changed."
        )
    return list(value)


def _read_bytes(config_path: Path) -> bytes:
    try:
        return config_path.read_bytes()
    except OSError:
        raise WatchConfigError("The config file could not be read.") from None


def _decode_bytes(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise WatchConfigError("The config file is not UTF-8 text; nothing was changed.") from None


def read_watch_list(config_path: str | Path) -> list[str]:
    """Return the ``watched_folders`` entries exactly as stored (no validation of paths)."""
    text = _decode_bytes(_read_bytes(Path(config_path)))
    return _list_from_data(_parse_config_text(text))


def _rewrite(config_path: Path, decide) -> str:
    """Core edit. ``decide(current) -> (remove_indices, add_or_None, result)``.

    Returns ``result``. Raises ``WatchConfigError`` (config untouched) on any
    failure; leaves no temp file behind.
    """
    old = _read_bytes(config_path)
    text = _decode_bytes(old)
    data = _parse_config_text(text)
    current = _list_from_data(data)

    remove, add, result = decide(current)

    try:
        arr = _locate(text)
        if [e.value for e in arr.entries] != current:
            raise _LayoutError("tokenizer disagrees with the parser")
        new_text = _edit_array(text, arr, set(remove), add)
    except _LayoutError:
        raise WatchConfigError(
            "The 'watched_folders' entry in the config file is written in a layout that "
            "cannot be edited safely here; edit the file by hand. Nothing was changed."
        ) from None

    expected = [v for i, v in enumerate(current) if i not in set(remove)]
    if add is not None:
        expected.append(add)
    new_data = _parse_config_text(new_text)
    want = dict(data)
    want[KEY] = expected
    if new_data != want:
        raise WatchConfigError("The edited config did not check out; nothing was changed.")

    _commit(config_path, old, new_text)
    return result


def _commit(config_path: Path, old: bytes, new_text: str, verify=None) -> None:
    """Write ``new_text`` over ``config_path`` safely (shared by every config edit).

    ``old`` is the exact bytes the edit was computed from. The text goes to a
    temp file next to the config and is checked with the real ``load_config``
    (and ``verify(config) -> bool`` when given); then the file is re-read and
    refused if it no longer matches ``old``; ``old`` is copied to ``<file>.bak``
    and the temp file replaces the config. Raises ``WatchConfigError`` (config
    untouched, no temp file left) on any failure.
    """
    old_hash = hashlib.sha256(old).hexdigest()
    new_bytes = new_text.encode("utf-8")
    tmp_name = ""
    try:
        fd, tmp_name = tempfile.mkstemp(
            dir=config_path.parent, prefix=config_path.name + ".", suffix=".tmp"
        )
        with os.fdopen(fd, "wb") as handle:
            handle.write(new_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            loaded = load_config(Path(tmp_name))
        except ConfigError:
            raise WatchConfigError(
                "The edited config failed validation; nothing was changed."
            ) from None
        if verify is not None and not verify(loaded):
            raise WatchConfigError(
                "The edited config did not load with the expected values; nothing was changed."
            )
        if hashlib.sha256(_read_bytes(config_path)).hexdigest() != old_hash:
            raise WatchConfigError(
                "The config file changed while it was being edited; nothing was changed. Try again."
            )
        try:
            backup_path(config_path).write_bytes(old)
            os.replace(tmp_name, config_path)
        except OSError:
            raise WatchConfigError(
                "The config file could not be written (is it open elsewhere?); "
                "nothing was changed."
            ) from None
        tmp_name = ""
    except OSError:
        raise WatchConfigError("The config file could not be written; nothing was changed.") from None
    finally:
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


# ------------------------------------------------------------ folder checks

_BAD_CHARS = set('<>"|?*')


def normalize_folder(root: str | Path, text: str) -> str:
    """Return the stored form of ``text`` (string-only; no file system access).

    Relative path with forward slashes, ``"."`` for the root; backslashes are
    accepted and an absolute path inside ``root`` is converted. Raises
    ``ValueError`` (message safe to show) if empty, outside the root, or
    containing ``..`` or characters Windows does not allow.
    """
    raw = str(text).strip()
    if not raw:
        raise ValueError("Enter a folder.")
    if any(c in _BAD_CHARS or ord(c) < 32 for c in raw):
        raise ValueError("The folder contains characters that Windows does not allow.")
    segs = [s for s in re.split(r"[\\/]+", raw) if s]
    if ".." in segs:
        raise ValueError("The folder must not contain '..'.")
    if os.path.isabs(raw) or raw.startswith(("/", "\\")):
        try:
            stored = db.to_rel_path(raw, root, allow_root=True)
        except ValueError:
            raise ValueError("The folder is outside the OneDrive root.") from None
    else:
        try:
            stored = db.normalize_rel_path(raw, allow_root=True)
        except ValueError:
            raise ValueError(
                "The folder must be a path inside the OneDrive root (relative, or absolute under it)."
            ) from None
    if any(s.endswith((" ", ".")) for s in stored.split("/") if s):
        raise ValueError("Folder names cannot end with a space or a dot.")
    return stored or "."


def _parts(stored: str) -> list[str]:
    return [] if stored == "." else [p.casefold() for p in stored.split("/") if p]


def _entry_parts(root: str | Path, entry: str) -> list[str]:
    try:
        return _parts(normalize_folder(root, entry))
    except ValueError:
        return [p.casefold() for p in re.split(r"[\\/]+", entry) if p and p != "."]


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _real_entry_parts(root: Path, real_root: Path, entry: str) -> list[str]:
    """An existing entry as the folder it really is (links and 8.3 short names resolved).

    Falls back to the entry's text when it does not name an existing folder
    inside the root. A stat and a resolve only; no file content is read.
    """
    try:
        target = root.joinpath(*[p for p in normalize_folder(root, entry).split("/") if p != "."])
        if target.is_dir():
            real = target.resolve()
            if _inside(real, real_root):
                return [p.casefold() for p in real.relative_to(real_root).parts]
    except (ValueError, OSError, RuntimeError):
        pass
    return _entry_parts(root, entry)


def _conflict(new_parts: list[str], entries: list[tuple[str, list[str]]]) -> str | None:
    """Why a folder with ``new_parts`` clashes with a watched entry, or None."""
    for entry, cur_parts in entries:
        if cur_parts == new_parts:
            return f'"{entry}" is already watched.'
        if len(cur_parts) < len(new_parts) and new_parts[:len(cur_parts)] == cur_parts:
            if entry.strip() in (".", "") or not cur_parts:
                return (
                    'The whole library (".") is already watched and already covers every '
                    "folder. To watch only specific folders, remove \".\" first."
                )
            return f'This folder is inside "{entry}", which is already watched.'
        if len(new_parts) < len(cur_parts) and cur_parts[:len(new_parts)] == new_parts:
            return (
                f'This folder contains "{entry}", which is already watched; '
                "remove that one first."
            )
    return None


def covering_entries(root: str | Path, folder: str, entries: list[str]) -> list[str]:
    """The entries of ``entries`` other than ``folder`` itself that contain ``folder``.

    An entry covers ``folder`` when it is ``"."``, an ancestor, or the same folder
    written differently (case, backslashes, a junction to it). Same segment-aware,
    link-resolved comparison as the nesting checks of ``validate_new_folder``;
    read-only.
    """
    root_path = Path(root)
    try:
        real_root = root_path.resolve()
    except (OSError, RuntimeError):
        real_root = root_path
    mine = _real_entry_parts(root_path, real_root, folder)
    return [
        e for e in entries
        if e != folder
        and (lambda cur: len(cur) <= len(mine) and mine[:len(cur)] == cur)(
            _real_entry_parts(root_path, real_root, e))
    ]


ROOT_REFUSED = "This is the root folder (your whole profile); pick a folder inside it"


def validate_new_folder(
    root: str | Path, text: str, current: list[str], *, allow_root: bool = False
) -> tuple[str | None, str | None]:
    """Check a folder to add. Returns ``(stored, None)`` or ``(None, error_message)``.

    Refuses: the root itself (``"."``, the root's absolute path, or a link inside
    the root that points back at it; ``ROOT_REFUSED``, with a profile as
    the root it would scan everything) unless ``allow_root`` (only for putting
    back an entry that was just removed); empty; outside the root; ``..``; not
    existing; not a directory;
    resolving (junction / symlink followed) outside the root; already watched
    (case-insensitive); nested inside a watched folder or containing one.

    ``stored`` is the folder as it really is on disk: on-disk case, 8.3 short
    names expanded and links inside the root replaced by their target, so
    ``LONGFO~1`` or a junction to a watched folder cannot slip past the
    duplicate and nesting checks and get the same PDFs recorded twice under
    another path. The checks run on the typed form first (clear
    messages for folders that do not exist) and again on the real form.
    """
    try:
        stored = normalize_folder(root, text)
    except ValueError as exc:
        return None, str(exc)
    if stored == "." and not allow_root:
        return None, ROOT_REFUSED

    problem = _conflict(_parts(stored), [(e, _entry_parts(root, e)) for e in current])
    if problem is not None:
        return None, problem

    root_path = Path(root)
    target = root_path.joinpath(*[p for p in stored.split("/") if p != "."])
    try:
        real_root = root_path.resolve()
        real = target.resolve()
    except (OSError, RuntimeError):
        return None, "The folder could not be resolved."
    if not _inside(real, real_root):
        return None, "The folder resolves to a place outside the OneDrive root."
    try:
        if not target.exists():
            return None, "The folder does not exist."
        if not target.is_dir():
            return None, "That path is a file, not a folder."
    except OSError:
        return None, "The folder could not be checked."

    rel = real.relative_to(real_root)  # the folder exists, so ``real`` is its final path
    canonical = rel.as_posix() if rel.parts else "."
    if canonical == "." and not allow_root:
        return None, ROOT_REFUSED
    problem = _conflict(
        _parts(canonical), [(e, _real_entry_parts(root_path, real_root, e)) for e in current]
    )
    if problem is not None:
        return None, problem
    return canonical, None


# ------------------------------------------------------------- public edits


def add_folder(
    config_path: str | Path, root: str | Path, text: str, *, allow_root: bool = False
) -> str:
    """Validate ``text`` against the file's CURRENT list and append it; return the stored form.

    ``allow_root`` lets the root (``"."``) back in; only for restoring an entry whose
    removal failed (see ``validate_new_folder``).

    Raises ``FolderRefusedError`` (message safe to show) if refused, or
    ``WatchConfigError`` if the file could not be edited. The config is
    unchanged on any error.
    """

    def decide(current: list[str]):
        stored, error = validate_new_folder(root, text, current, allow_root=allow_root)
        if error is not None:
            raise FolderRefusedError(error)
        return [], stored, stored

    return _rewrite(Path(config_path), decide)


def remove_folder(config_path: str | Path, stored: str) -> str:
    """Remove ``stored`` (must exactly equal a current entry; every identical entry goes).

    Returns ``stored``. Removing the last entry leaves ``watched_folders = []``.
    Raises ``FolderRefusedError`` if there is no such entry.
    """

    def decide(current: list[str]):
        idx = [i for i, v in enumerate(current) if v == stored]
        if not idx:
            raise FolderRefusedError("That folder is not in the watch list.")
        return idx, None, stored

    return _rewrite(Path(config_path), decide)


# ------------------------------------------------------------- root rebase

ROOT_KEY = "onedrive_root"
MAILTO_KEY = "mailto"


def _locate_string(text: str, key: str) -> _Entry:
    """Find the top-level ``key = "..."`` (a single-line string); raise if absent or unclear."""
    n = len(text)
    i = 0
    in_table = False
    found: _Entry | None = None
    while True:
        i = _skip_blank(text, i)
        if i >= n:
            break
        if text[i] == "[":
            in_table = True
            i = _skip_line(text, i)
            continue
        segs, i = _parse_key(text, i)
        if i >= n or text[i] != "=":
            raise _LayoutError("bad statement")
        i = _skip_blank(text, i + 1, newlines=False)
        if segs[0] == key and not in_table:
            if len(segs) > 1:
                raise _LayoutError("dotted key")
            if found is not None:
                raise _LayoutError("duplicate key")
            if i >= n or text[i] not in "\"'" or text.startswith(text[i] * 3, i):
                raise _LayoutError("not a plain string")
            end = _scan_string(text, i)
            found = _Entry(i, end, _decode_string(text[i:end]))
            i = end
        else:
            i = _skip_value(text, i)
        i = _skip_blank(text, i, newlines=False)
        if i < n and text[i] != "\n":
            raise _LayoutError("unexpected text after a value")
    if found is None:
        raise _LayoutError(f"{key} not found at the top level")
    return found


def set_mailto(config_path: str | Path, address: str) -> None:
    """Store the Crossref contact address: replace the ``mailto`` value or add the key.

    A text edit that keeps every other byte, written like ``add_folder``. Raises
    ``WatchConfigError`` (config unchanged) if the file cannot be edited.
    """
    path = Path(config_path)
    old = _read_bytes(path)
    text = _decode_bytes(old)
    data = _parse_config_text(text)
    try:
        if MAILTO_KEY in data:
            entry = _locate_string(text, MAILTO_KEY)
            value = quote_entry(address, literal=text[entry.start] == "'")
            new_text = text[:entry.start] + value + text[entry.end:]
        else:  # a new line above the root's, which is always at the top level
            start = _line_start(text, _locate_string(text, ROOT_KEY).start)
            line = f"{MAILTO_KEY} = {quote_entry(address)}{_newline_style(text, start)}"
            new_text = text[:start] + line + text[start:]
    except _LayoutError:
        raise WatchConfigError(
            "The config file is written in a layout that cannot be edited safely here; "
            "edit it by hand. Nothing was changed."
        ) from None
    if _parse_config_text(new_text) != {**data, MAILTO_KEY: address}:
        raise WatchConfigError("The edited config did not check out; nothing was changed.")
    _commit(path, old, new_text, lambda cfg: cfg.mailto == address)


def _same_path(a: str, b: str) -> bool:
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


@dataclass
class _RebasePlan:
    old: bytes
    new_text: str
    expected: dict  # what ``tomllib`` must give for ``new_text``
    watched: list[str]  # the prefixed ``watched_folders``


def _build_rebase(
    config_path: Path,
    old_root: str | Path,
    new_root: str | Path,
    prefix: str,
) -> _RebasePlan:
    """Compute the rebased config text and check it; writes nothing."""
    old = _read_bytes(config_path)
    text = _decode_bytes(old)
    data = _parse_config_text(text)
    current = _list_from_data(data)

    root_now = data.get(ROOT_KEY)
    if not isinstance(root_now, str) or not _same_path(root_now, str(old_root)):
        raise WatchConfigError(
            "The config's 'onedrive_root' is not the old root given; nothing was changed."
        )
    new_root_s = str(new_root)
    if not new_root_s.strip() or not os.path.isabs(new_root_s) or not Path(new_root_s).is_dir():
        raise WatchConfigError(
            "The new root must be an absolute path to an existing folder; nothing was changed."
        )
    try:
        pre = normalize_folder(new_root_s, str(prefix))
    except ValueError:
        raise WatchConfigError(
            "The prefix must be a folder path under the new root; nothing was changed."
        ) from None
    if pre == ".":
        raise WatchConfigError(
            "The prefix must name a folder under the new root; nothing was changed."
        )

    watched: list[str] = []
    for entry in current:
        try:
            rel = normalize_folder(str(old_root), entry)
        except ValueError:
            raise WatchConfigError(
                "A 'watched_folders' entry cannot be rebased; nothing was changed."
            ) from None
        watched.append(pre if rel == "." else f"{pre}/{rel}")

    try:
        root_entry = _locate_string(text, ROOT_KEY)
        arr = _locate(text)
        if root_entry.value != root_now or [e.value for e in arr.entries] != current:
            raise _LayoutError("tokenizer disagrees with the parser")
        edits: list[tuple[int, int, str]] = [
            (root_entry.start, root_entry.end,
             quote_entry(new_root_s, literal=text[root_entry.start] == "'")),
        ]
        for e, value in zip(arr.entries, watched):
            edits.append((e.start, e.end, quote_entry(value, literal=text[e.start] == "'")))
    except _LayoutError:
        raise WatchConfigError(
            "'onedrive_root' or 'watched_folders' in the config file is written in a layout "
            "that cannot be edited safely here; edit the file by hand. Nothing was changed."
        ) from None
    new_text = text
    for start, end, repl in sorted(edits, key=lambda t: (t[0], t[1]), reverse=True):
        new_text = new_text[:start] + repl + new_text[end:]

    expected = dict(data)
    expected[ROOT_KEY] = new_root_s
    expected[KEY] = watched
    if _parse_config_text(new_text) != expected:
        raise WatchConfigError("The edited config did not check out; nothing was changed.")
    return _RebasePlan(old=old, new_text=new_text, expected=expected, watched=watched)


def plan_config_rebase(
    config_path: str | Path,
    *,
    old_root: str | Path,
    new_root: str | Path,
    prefix: str,
) -> str:
    """Return the config text ``rebase_config`` would write; nothing is written.

    Runs every check except the final ``load_config`` of a temp file (it does
    check that ``new_root`` is an existing absolute folder). Raises
    ``WatchConfigError`` for the same reasons as ``rebase_config``.
    """
    return _build_rebase(Path(config_path), old_root, new_root, prefix).new_text


def rebase_config(
    config_path: str | Path,
    *,
    old_root: str | Path,
    new_root: str | Path,
    prefix: str,
) -> list[str]:
    """Point the config at a larger root: the root is ``new_root`` and every entry is prefixed.

    ``prefix`` is the old root's folder relative to ``new_root`` (forward
    slashes; ``"."`` or a path outside ``new_root`` is refused). Only two
    things change, as a text edit that keeps every other byte: the
    ``onedrive_root`` value (quote style kept) and each ``watched_folders``
    entry (``"."`` becomes ``prefix``, ``"a/b"`` becomes ``prefix/a/b``).

    ``old_root`` must be the config's current ``onedrive_root`` (so running it
    twice is refused). Written like ``add_folder``: checked with ``tomllib`` and
    the real ``load_config`` on a temp file, ``<file>.bak`` of the old bytes,
    hash check, atomic replace. Returns the new ``watched_folders``. Messages
    never contain the config text, ``mailto`` or any path.
    """
    path = Path(config_path)
    plan = _build_rebase(path, old_root, new_root, prefix)
    expected = plan.expected

    def verify(cfg) -> bool:
        return (
            cfg.onedrive_root == expected[ROOT_KEY]
            and cfg.watched_folders == plan.watched
            and cfg.mailto == expected.get(MAILTO_KEY, "")
        )

    _commit(path, plan.old, plan.new_text, verify)
    return list(plan.watched)
