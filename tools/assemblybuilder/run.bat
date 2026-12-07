@echo off
rem Run PB Assembly Builder from source. Prefer AssemblyBuilder.exe for a no-Python install.
cd /d "%~dp0"
python -c "import openpyxl, pymupdf" 2>nul || pip install openpyxl pymupdf
if errorlevel 1 echo If PyMuPDF could not be installed, PDF drawing updates will be unavailable.
python assemblybuilder.py
pause
