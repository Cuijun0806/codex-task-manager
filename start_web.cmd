@echo off
setlocal
cd /d "%~dp0"
where python.exe >nul 2>nul
if not errorlevel 1 (
  python.exe -c "import sys; raise SystemExit(sys.version_info < (3, 10))" >nul 2>nul
  if not errorlevel 1 (
    python.exe -B -X utf8 -m scheduler_app.server --open %*
    if errorlevel 1 pause
    exit /b
  )
)
py -3 -c "import sys; raise SystemExit(sys.version_info < (3, 10))" >nul 2>nul
if errorlevel 1 (
  echo Python 3.10 or newer is required.
  pause
  exit /b 1
)
py -3 -B -X utf8 -m scheduler_app.server --open %*
if errorlevel 1 pause
