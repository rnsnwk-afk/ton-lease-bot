#!/bin/sh
cd "$(dirname "$0")" || exit 1
exec .venv/bin/python botctl.py "${1:-status}"
