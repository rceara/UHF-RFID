#!/bin/sh
# Create/update the project venv when needed, then launch the RFID CLI.
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
VENV_DIR="$SCRIPT_DIR/.venv"
REQUIREMENTS="$SCRIPT_DIR/requirements.txt"
PYTHON="$VENV_DIR/bin/python"
STAMP="$VENV_DIR/.requirements.sha256"

if ! command -v python3 >/dev/null 2>&1; then
    printf '%s\n' "Error: python3 is required. Install it with your system package manager." >&2
    exit 1
fi

if [ ! -x "$PYTHON" ]; then
    printf '%s\n' "Setting up the Python environment..."
    if ! python3 -m venv "$VENV_DIR"; then
        printf '%s\n' "Could not create the virtual environment. On Ubuntu, install it with:" >&2
        printf '%s\n' "  sudo apt install -y python3-full python3-venv" >&2
        exit 1
    fi
fi

REQUIREMENTS_HASH=$(sha256sum "$REQUIREMENTS" | cut -d ' ' -f 1)
SAVED_HASH=
if [ -f "$STAMP" ]; then
    IFS= read -r SAVED_HASH < "$STAMP" || true
fi

if [ "$REQUIREMENTS_HASH" != "$SAVED_HASH" ]; then
    printf '%s\n' "Installing/updating project dependencies..."
    "$PYTHON" -m pip install -r "$REQUIREMENTS"
    printf '%s\n' "$REQUIREMENTS_HASH" > "$STAMP"
fi

exec "$PYTHON" "$SCRIPT_DIR/yrm100.py" "$@"
