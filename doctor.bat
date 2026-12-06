@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHON=python"
if exist ".venv\Scripts\python.exe" set "PYTHON=.venv\Scripts\python.exe"

"%PYTHON%" run.py --doctor
set "RC=%ERRORLEVEL%"
echo.
echo Send reports\doctor_*.zip to support.
if not defined TENDERBOT_NO_PAUSE pause
exit /b %RC%
