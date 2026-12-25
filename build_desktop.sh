#!/usr/bin/env bash
# Build the refdiver desktop app (PyInstaller onedir) into dist/refdiver on Linux and macOS.
#
# Runs refdiver-desktop.spec with the repo's .venv Python (or the python3 on PATH when there is
# no .venv, as on a CI runner). Writes only inside this repo: build/ (work files) and
# dist/refdiver/ (the result: the windowed binary `refdiver`, the console variant
# `refdiver-console` and their libraries); on macOS also dist/refdiver.app (unsigned, not
# notarised). Nothing is written into refdiver/, and no database, config or PDF is touched.
#
# If PyInstaller is not installed (or not the pinned version), the pinned build requirements
# (requirements-build.txt) are installed into that Python's environment with pip. Re-running is
# safe: build/ and dist/refdiver are rebuilt from scratch each time.
#
# Usage:
#   ./build_desktop.sh [--python PATH] [--dry-run]
#
#   --python PATH   Python to build with (default: .venv/bin/python, else python3).
#   --dry-run       Print what would be run and changed, then stop without doing anything.
#   -h, --help      Show this text.
#
# On Windows use build_desktop.ps1 instead.

set -euo pipefail

usage() {
    sed -n '2,19p' "$0" | sed 's/^# \{0,1\}//'
}

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
python=""
dry_run=0

while [ $# -gt 0 ]; do
    case "$1" in
        --python)
            [ $# -ge 2 ] || { echo "build_desktop.sh: --python needs a path" >&2; exit 2; }
            python="$2"
            shift 2
            ;;
        --dry-run | -n)
            dry_run=1
            shift
            ;;
        -h | --help)
            usage
            exit 0
            ;;
        *)
            echo "build_desktop.sh: unknown argument: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

# What this system builds. Windows (Git Bash and similar) is only tolerated so that --dry-run
# can show a plan there; build_desktop.ps1 is the supported way to build on Windows.
system="$(uname -s)"
case "$system" in
    Linux)
        app_dir_note=""
        binary="refdiver"
        ;;
    Darwin)
        app_dir_note="and dist/refdiver.app (unsigned, not notarised)"
        binary="refdiver"
        ;;
    MINGW* | MSYS* | CYGWIN*)
        app_dir_note=""
        binary="refdiver.exe"
        ;;
    *)
        echo "build_desktop.sh: unsupported system: $system" >&2
        exit 2
        ;;
esac

if [ -z "$python" ]; then
    for candidate in "$repo/.venv/bin/python" "$repo/.venv/Scripts/python.exe"; do
        if [ -x "$candidate" ]; then
            python="$candidate"
            break
        fi
    done
fi
if [ -z "$python" ]; then
    python="$(command -v python3 || command -v python || true)"
fi
if [ -z "$python" ] || ! command -v "$python" > /dev/null 2>&1; then
    echo "build_desktop.sh: Python not found (create the .venv first, or pass --python)." >&2
    exit 1
fi

spec="$repo/refdiver-desktop.spec"
req_build="$repo/requirements-build.txt"
work="$repo/build"
dist="$repo/dist"
out="$dist/refdiver"
app="$dist/refdiver.app"
for file in "$spec" "$req_build"; do
    [ -f "$file" ] || { echo "build_desktop.sh: missing file: $file" >&2; exit 1; }
done

pinned="$(sed -n 's/^[[:space:]]*pyinstaller[[:space:]]*==[[:space:]]*\([^[:space:];]*\).*/\1/p' \
    "$req_build" | head -n 1 | tr -d '\r')"
[ -n "$pinned" ] || { echo "build_desktop.sh: pyinstaller is not pinned in requirements-build.txt" >&2; exit 1; }
installed="$("$python" -m pip show pyinstaller 2> /dev/null | sed -n 's/^Version:[[:space:]]*//p' | tr -d '\r' || true)"

echo "refdiver desktop build"
echo "  system:      $system"
echo "  repo:        $repo"
echo "  python:      $python"
echo "  pyinstaller: pinned $pinned, installed ${installed:-none}"
if [ "$installed" != "$pinned" ]; then
    echo "  will run:    $python -m pip install -r requirements-build.txt   (into that environment only)"
fi
if [ "$system" = "Darwin" ]; then
    echo "  will delete and recreate: $work, $out and $app"
else
    echo "  will delete and recreate: $work and $out"
fi
echo "  will run:    $python -m PyInstaller --noconfirm --clean --workpath build --distpath dist refdiver-desktop.spec"
echo "  result:      $out/$binary (windowed) and refdiver-console${binary#refdiver}${app_dir_note:+ $app_dir_note}"
if [ "$dry_run" -eq 1 ]; then
    echo "Dry run: nothing was changed."
    exit 0
fi

if [ "$installed" != "$pinned" ]; then
    "$python" -m pip install -r "$req_build"
fi

# Remove only the folders this script owns, and only if they sit inside the repo.
for folder in "$work" "$out" "$app"; do
    if [ -e "$folder" ]; then
        resolved="$(cd "$(dirname "$folder")" && pwd)/$(basename "$folder")"
        case "$resolved" in
            "$repo"/*) rm -rf -- "$resolved" ;;
            *) echo "build_desktop.sh: refusing to delete a folder outside the repo: $resolved" >&2; exit 1 ;;
        esac
    fi
done

cd "$repo"
# PyInstaller hooks may import packages; keep them from writing __pycache__ into refdiver/.
PYTHONDONTWRITEBYTECODE=1 "$python" -m PyInstaller --noconfirm --clean \
    --workpath "$work" --distpath "$dist" "$spec"

[ -f "$out/$binary" ] || { echo "build_desktop.sh: build finished but $out/$binary is missing." >&2; exit 1; }
if [ "$system" = "Darwin" ] && [ ! -d "$app" ]; then
    echo "build_desktop.sh: build finished but $app is missing." >&2
    exit 1
fi
if [ "$system" = "Darwin" ] && ! codesign --verify --deep --strict "$app" 2> /dev/null; then
    # Apple silicon runs only signed code; an invalid signature reads as a "damaged" app.
    echo "build_desktop.sh: re-signing $app ad hoc (its signature did not verify)"
    codesign --force --deep --sign - "$app"
    codesign --verify --deep --strict "$app"
fi
size="$(du -sk "$out" | cut -f1)"
echo "Built $out/$binary ($((size / 1024)) MB in $out)"
if [ "$system" = "Darwin" ]; then
    echo "Built $app (unsigned: the first start needs a confirmation in System Settings > Privacy & Security)"
fi
