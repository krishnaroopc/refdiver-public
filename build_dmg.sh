#!/usr/bin/env bash
# Build the macOS disk image dist/installer/refdiver-<version>-macos-<arch>.dmg from
# dist/refdiver.app (run build_desktop.sh first). macOS only: uses codesign and hdiutil.
#
# The image holds refdiver.app, a link to /Applications (drag the app onto it to install),
# LICENSE and THIRD_PARTY_NOTICES.md. The app is ad-hoc signed only (no Developer ID) and not
# notarised, so macOS asks for a confirmation on its first start. Writes only
# dist/installer/ inside this repo and a temporary staging folder that is removed afterwards.
#
# Usage:
#   ./build_dmg.sh [--dry-run]
#
#   --dry-run   Print what would be built, then stop without doing anything.
#   -h, --help  Show this text.
#
# On Windows use build_installer.ps1 instead.

set -euo pipefail

usage() {
    sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'
}

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
dry_run=0
while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run | -n) dry_run=1; shift ;;
        -h | --help) usage; exit 0 ;;
        *) echo "build_dmg.sh: unknown argument: $1" >&2; usage >&2; exit 2 ;;
    esac
done

version="$(sed -n 's/^__version__[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' \
    "$repo/refdiver/__init__.py" | head -n 1 | tr -d '\r')"
[ -n "$version" ] || { echo "build_dmg.sh: could not read __version__ from refdiver/__init__.py" >&2; exit 1; }
arch="$(uname -m)"
app="$repo/dist/refdiver.app"
out_dir="$repo/dist/installer"
dmg="$out_dir/refdiver-$version-macos-$arch.dmg"

echo "refdiver disk image $version"
echo "  app:    $app"
echo "  result: $dmg"
if [ "$dry_run" -eq 1 ]; then
    echo "Dry run: nothing was changed."
    exit 0
fi

[ "$(uname -s)" = "Darwin" ] || { echo "build_dmg.sh: needs macOS (hdiutil)" >&2; exit 2; }
[ -d "$app" ] || { echo "build_dmg.sh: $app is missing; run build_desktop.sh first" >&2; exit 1; }

# A broken signature makes macOS report the app as "damaged" instead of asking to open it.
codesign --verify --deep --strict "$app"

stage="$(mktemp -d "${TMPDIR:-/tmp}/refdiver-dmg.XXXXXX")"
trap 'rm -rf -- "$stage"' EXIT
ditto "$app" "$stage/refdiver.app"  # keeps symbolic links, permissions and signatures
ln -s /Applications "$stage/Applications"
cp "$repo/LICENSE" "$repo/THIRD_PARTY_NOTICES.md" "$stage/"

mkdir -p "$out_dir"
rm -f -- "$dmg"
hdiutil create -volname "refdiver $version" -srcfolder "$stage" -fs HFS+ -format UDZO \
    -ov "$dmg"
hdiutil verify "$dmg"
echo "Built $dmg ($(du -h "$dmg" | cut -f1))"
