#!/usr/bin/env bash
# Shortcut for: .venv/bin/python -m autopost <command> ...   Try: ./autopost.sh --help
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="$DIR/.venv/bin/python"
[ -x "$PY" ] || PY=python3
cd "$DIR" && exec "$PY" -m autopost "$@"
