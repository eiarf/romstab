#!/usr/bin/env sh
# Wrapper for Linux/macOS/WSL: ./romstab.sh run --suite quick
DIR="$(cd "$(dirname "$0")" && pwd)"
PYTHONPATH="$DIR${PYTHONPATH:+:$PYTHONPATH}" exec python3 -m romstab "$@"
