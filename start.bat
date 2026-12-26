@echo off
rem Windows: double-click to run the CRM on this computer (install Python 3 from python.org first).
cd /d "%~dp0app"
if not exist "..\data" mkdir "..\data"
set "CRM_DB=%~dp0data\crm_data.db"
set PYTHONUTF8=1
set PY=python
where py >nul 2>nul && set PY=py -3
%PY% -c "import sys; sys.exit(sys.version_info < (3, 9))" 2>nul
if errorlevel 1 (
  echo.
  echo  Python is missing or too old. Install it from https://www.python.org/downloads/
  echo  Tick "Add python.exe to PATH" in the installer, then double-click start.bat again.
  echo.
  pause
  exit /b 1
)
if not exist "..\data\extras_ok.txt" (
  echo First start: adding time zones, PDF proposals and phone notifications...
  %PY% -m pip install --quiet --disable-pip-version-check tzdata reportlab cryptography pillow && echo ok> "..\data\extras_ok.txt"
)
%PY% crm.py
pause
