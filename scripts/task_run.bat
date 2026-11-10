@echo off
setlocal
cd /d "%~dp0.."
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHON=python"
if exist ".venv\Scripts\python.exe" set "PYTHON=.venv\Scripts\python.exe"

if not exist "logs" mkdir "logs"
echo [%date% %time%] --- start --- >> "logs\task_run.log"
"%PYTHON%" run.py --once --skip-if-locked >> "logs\task_run.log" 2>&1
set "RC=%ERRORLEVEL%"
echo [%date% %time%] --- finished, exit code %RC% --- >> "logs\task_run.log"
exit /b %RC%
