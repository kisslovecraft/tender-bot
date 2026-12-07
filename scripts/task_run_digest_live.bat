@echo off
setlocal
cd /d "%~dp0.."
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHON=python"
if exist ".venv\Scripts\python.exe" set "PYTHON=.venv\Scripts\python.exe"

if not exist "logs" mkdir "logs"
echo [%date% %time%] live digest start >> "logs\digest_live.log"
"%PYTHON%" run.py --update-auto >> "logs\digest_live.log" 2>&1
"%PYTHON%" run.py --digest-live >> "logs\digest_live.log" 2>&1
set "RC=%ERRORLEVEL%"
echo [%date% %time%] live digest finished, exit code %RC% >> "logs\digest_live.log"
exit /b %RC%
