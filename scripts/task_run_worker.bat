@echo off
setlocal
cd /d "%~dp0.."
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHON=python"
if exist ".venv\Scripts\python.exe" set "PYTHON=.venv\Scripts\python.exe"

if not exist "logs" mkdir "logs"
echo [%date% %time%] --- worker start --- >> "logs\task_worker.log"
"%PYTHON%" run.py --worker >> "logs\task_worker.log" 2>&1
set "RC=%ERRORLEVEL%"
echo [%date% %time%] --- worker stopped, exit code %RC% --- >> "logs\task_worker.log"
exit /b %RC%
