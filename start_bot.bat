@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHON=python"
if exist ".venv\Scripts\python.exe" set "PYTHON=.venv\Scripts\python.exe"

title tender_bot - daemon
echo Bot started in scheduler mode. Press Ctrl+C to stop.
echo.
"%PYTHON%" run.py --update-auto
"%PYTHON%" run.py --daemon %*
set "RC=%ERRORLEVEL%"
echo.
echo Bot stopped. Exit code: %RC%
if not "%RC%"=="0" pause
exit /b %RC%
