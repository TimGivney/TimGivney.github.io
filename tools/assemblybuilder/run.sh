#!/bin/sh
set -eu
cd "$(dirname "$0")"
python3 -c "import openpyxl" 2>/dev/null || python3 -m pip install --user openpyxl
exec python3 assemblybuilder.py "$@"
