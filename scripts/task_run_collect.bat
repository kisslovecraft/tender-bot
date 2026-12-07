@echo off
setlocal
cd /d "%~dp0.."
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHON=python"
if exist ".venv\Scripts\python.exe" set "PYTHON=.venv\Scripts\python.exe"

if not exist "logs" mkdir "logs"
echo [%date% %time%] --- collect start --- >> "logs\task_collect.log"
"%PYTHON%" run.py --update-auto >> "logs\task_collect.log" 2>&1
"%PYTHON%" run.py --collect --skip-if-locked >> "logs\task_collect.log" 2>&1
set "RC=%ERRORLEVEL%"
echo [%date% %time%] --- collect finished, exit code %RC% --- >> "logs\task_collect.log"
exit /b %RC%
