@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHON=python"
if exist ".venv\Scripts\python.exe" set "PYTHON=.venv\Scripts\python.exe"

title tender_bot - deep worker
echo Deep-analysis worker started. Press Ctrl+C to stop.
echo Telegram buttons will be handled locally while this window is open.
echo.
"%PYTHON%" run.py --worker %*
set "RC=%ERRORLEVEL%"
echo.
echo Worker stopped. Exit code: %RC%
if not "%RC%"=="0" pause
exit /b %RC%
