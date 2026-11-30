@echo off
rem Run PB Assembly Builder from source. Prefer AssemblyBuilder.exe for a no-Python install.
cd /d "%~dp0"
python -c "import openpyxl" 2>nul || pip install openpyxl
python assemblybuilder.py
pause
