#!/usr/bin/env sh
# Creates a local virtual environment in .venv and installs the dependencies.
# Usage:  ./setup_venv.sh [python-executable]
set -e
cd "$(dirname "$0")"
PYTHON="${1:-python3}"

if [ ! -x .venv/bin/python ]; then
    echo "Creating virtual environment in .venv ..."
    "$PYTHON" -m venv .venv
fi

.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt

echo
echo "Done. Activate with:  . .venv/bin/activate"
echo "Run viewer with:      .venv/bin/python ngviewer.py"
