#!/usr/bin/env bash
# The core commands on a small folder, with keepone installed without any extra, so an import of
# an optional package on the way fails here. ExifTool may or may not be installed.
# Usage: bash tests/stdlib-smoke.sh KEEPONE_BIN_DIR
set -euo pipefail
bin=$(cd "${1:?usage: stdlib-smoke.sh KEEPONE_BIN_DIR}" && pwd)
tmp=$(mktemp -d "${TMPDIR:-/tmp}/keepone-smoke.XXXXXX")
trap 'rm -rf "$tmp"' EXIT
unset PYTHONPATH
cd "$tmp"

"$bin/python" - <<'PY'
import importlib.util
import sys

found = [m for m in ("mutagen", "guessit", "reverse_geocoder") if importlib.util.find_spec(m)]
if found:
    sys.exit(f"this environment must not have the optional packages, but has: {', '.join(found)}")
PY

photo=IMG_20180304_101010.jpg
mkdir -p main/Camera main/Music main/Video backup
printf '\377\330\377\331invented photo' > "main/Camera/$photo"
cp "main/Camera/$photo" "backup/$photo"
printf 'invented song' > main/Music/song.mp3
printf 'invented movie' > main/Video/Example.Movie.1942.1080p.mkv
printf 'invented notes' > main/notes.txt

checksums() {
    find main backup -type f | LC_ALL=C sort | while IFS= read -r file; do cksum "$file"; done
}
checksums > before.txt

run() {
    echo "+ keepone $*"
    "$bin/keepone" --catalog "$tmp/catalog.db" "$@" 2>&1 | tee out.txt
}

expect() {
    if ! grep -Eq -- "$1" "${2:-out.txt}"; then
        echo "stdlib smoke: expected '$1' in ${2:-out.txt}" >&2
        exit 1
    fi
}

run init
run add-store main "$tmp/main" --provider ssd --priority 100
run add-store backup "$tmp/backup" --provider hdd
run scan main
run scan backup
run hash main --all
run hash backup --all
run report
run plan
run apply plan.csv --dry-run
run metadata --dry-run
for package in mutagen guessit reverse_geocoder; do
    expect "$package +unavailable: not installed"
done
run metadata
expect 'Music tags skipped for 1 item\(s\): mutagen not installed'
expect 'Video names skipped for 1 item\(s\): guessit not installed'
run tags auto
run find kind:photo
expect "$photo"
run organize plan
expect "$photo" organize.csv

checksums > after.txt
if ! diff before.txt after.txt; then
    echo "stdlib smoke: the media files changed" >&2
    exit 1
fi
echo "stdlib smoke: passed"
