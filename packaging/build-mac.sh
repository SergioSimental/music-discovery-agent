#!/bin/bash
# Builds Music Scout for Macs:  dist/MusicScout-<version>-mac.dmg  (and the app itself, dist/Music Scout.app)
#
#     bash packaging/build-mac.sh
#     bash packaging/build-mac.sh --skip-tests      # when they've just been run
#
# It needs a Mac with macOS 14 or newer and Python 3.10+ with the project's packages (the project's .venv is used if
# there is one). PyInstaller is installed into that Python from packaging/requirements-build.txt.
#
# With a "universal" Python (the one from python.org) the app runs on both Apple and Intel Macs. If that can't be
# built, it's made for this Mac's own kind, and the file name says which (-mac-apple or -mac-intel).
#
# The app has a free "ad hoc" signature: enough to run, but not one from Apple, so the first time someone opens
# it macOS asks them to allow it in System Settings > Privacy & Security.
# GitHub Actions runs this same script (.github/workflows/mac.yml).
set -euo pipefail
cd "$(dirname "$0")/.."

[ "$(uname)" = "Darwin" ] || { echo "This builds the Mac app, so it only runs on a Mac." >&2; exit 1; }
if [ -x .venv/bin/python ]; then PY="$PWD/.venv/bin/python"; else PY="$(command -v python3)"; fi
VERSION="$("$PY" -c 'from music_scout.version import VERSION; print(VERSION)')"
echo "Building Music Scout $VERSION with $PY"

echo "1/6 Packages"
"$PY" -m pip install --quiet --disable-pip-version-check -r requirements.txt -r packaging/requirements-build.txt

if [ "${1:-}" = "--skip-tests" ]; then
    echo "2/6 Tests skipped"
else
    echo "2/6 Tests"
    QT_QPA_PLATFORM=offscreen "$PY" -m pytest -q
fi

echo "3/6 The app (PyInstaller)"
"$PY" packaging/make_icon.py
APP="dist/Music Scout.app"
build() {   # $1: universal2, or nothing for this Mac's own kind
    rm -rf "$APP" "dist/Music Scout" build
    MUSIC_SCOUT_MAC_ARCH="$1" "$PY" -m PyInstaller --noconfirm --clean --log-level WARN \
        --distpath dist --workpath build packaging/music_scout.spec
}
case "$(uname -m)" in arm64) OWN="mac-apple" ;; *) OWN="mac-intel" ;; esac
KIND="$OWN"
# The interpreter itself, not a link to it. Two kinds of code in it: a universal Python.
if lipo -archs "$("$PY" -c 'import os, sys; print(os.path.realpath(sys.executable))')" | grep -q "x86_64.*arm64\|arm64.*x86_64" \
        && build universal2; then
    KIND="mac"
else
    echo "    Not for both kinds of Mac: building for this one ($OWN)."
    build ""
fi

echo "4/6 Checking the signature"
codesign --verify --deep --strict "$APP" || {
    echo "    Signing it again"
    codesign --force --deep --sign - "$APP"
    codesign --verify --deep --strict "$APP"
}

echo "5/6 Checking the built app starts"
"$APP/Contents/MacOS/Music Scout" --self-check || { echo "The built app failed its self-check." >&2; exit 1; }

echo "6/6 The disk image"
DMG="dist/MusicScout-$VERSION-$KIND.dmg"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
ditto "$APP" "$STAGE/Music Scout.app"
ln -s /Applications "$STAGE/Applications"
rm -f dist/MusicScout-*.dmg
for try in 1 2 3; do   # hdiutil sometimes answers "Resource busy" and works a moment later
    hdiutil create -quiet -volname "Music Scout" -srcfolder "$STAGE" -ov -format UDZO "$DMG" && break
    [ "$try" = 3 ] && { echo "Couldn't make the disk image." >&2; exit 1; }
    sleep 5
done

echo
echo "Done: $DMG ($(du -h "$DMG" | cut -f1 | tr -d ' '))"
echo "Runs on: $(lipo -archs "$APP/Contents/MacOS/Music Scout")"
echo "SHA-256: $(shasum -a 256 "$DMG" | cut -d' ' -f1)"
