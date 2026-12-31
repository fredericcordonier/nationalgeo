#!/usr/bin/env sh
set -eu
cd "$(dirname "$0")"

PYTHON="${1:-python3}"
BUILD_ENV=".build-venv"
ARCH="$(uname -m)"
OUTPUT="dist/nationalgeo-viewer-linux-${ARCH}.tar.gz"

if [ -e "$OUTPUT" ]; then
    echo "Output already exists: $OUTPUT" >&2
    echo "Move or remove it before rebuilding." >&2
    exit 1
fi

if [ ! -x "$BUILD_ENV/bin/python" ] || ! "$BUILD_ENV/bin/python" -m pip --version >/dev/null 2>&1; then
    if ! "$PYTHON" -m venv "$BUILD_ENV" >/dev/null 2>&1; then
        if [ -x .venv/bin/python ]; then
            BUILD_ENV=".venv"
            echo "Using the existing .venv because ensurepip is unavailable."
        else
            echo "Could not create $BUILD_ENV. Install python3-venv or run ./setup_venv.sh first." >&2
            exit 1
        fi
    fi
fi

"$BUILD_ENV/bin/python" -m pip install --upgrade pip
"$BUILD_ENV/bin/python" -m pip install -r requirements-build.txt

BUILD_DIR="$(mktemp -d "${TMPDIR:-/tmp}/nationalgeo-build.XXXXXX")"
trap 'rm -rf "$BUILD_DIR"' EXIT HUP INT TERM

"$BUILD_ENV/bin/pyinstaller" \
    --noconfirm \
    --clean \
    --onedir \
    --name nationalgeo-viewer \
    --exclude-module cv2 \
    --exclude-module rapidocr \
    --exclude-module numpy \
    --exclude-module onnxruntime \
    --distpath "$BUILD_DIR/dist" \
    --workpath "$BUILD_DIR/work" \
    --specpath "$BUILD_DIR/spec" \
    ngviewer.py

cp nationalgeo.default.json "$BUILD_DIR/dist/nationalgeo-viewer/nationalgeo.json"
mkdir -p dist
tar -czf "$OUTPUT" -C "$BUILD_DIR/dist" nationalgeo-viewer
printf 'Created %s\n' "$OUTPUT"
