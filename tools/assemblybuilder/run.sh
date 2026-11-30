#!/bin/sh
set -eu
cd "$(dirname "$0")"
python3 -c "import openpyxl" 2>/dev/null || python3 -m pip install --user openpyxl
if ! python3 -c "import pymupdf" 2>/dev/null; then
    python3 -m pip install --user pymupdf || echo "PyMuPDF could not be installed; PDF drawing updates will be unavailable."
fi
exec python3 assemblybuilder.py "$@"
