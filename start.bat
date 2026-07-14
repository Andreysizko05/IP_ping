@echo off
setlocal
cd /d "%~dp0"

where py >nul 2>nul
if %errorlevel%==0 (
  py -3 server.py
) else (
  python server.py
)

if not %errorlevel%==0 (
  echo.
  echo Python 3 is required. Install it from https://www.python.org/downloads/
  pause
)
