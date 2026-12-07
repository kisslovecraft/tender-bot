@echo off
setlocal
cd /d "%~dp0.."
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHON=python"
if exist ".venv\Scripts\python.exe" set "PYTHON=.venv\Scripts\python.exe"

if not exist "logs" mkdir "logs"
echo [%date% %time%] --- review start --- >> "logs\task_review.log"

echo [%date% %time%] auto-update >> "logs\task_review.log"
"%PYTHON%" run.py --update-auto >> "logs\task_review.log" 2>&1

echo [%date% %time%] gate-sync >> "logs\task_review.log"
"%PYTHON%" run.py --gate-sync --gate-agent >> "logs\task_review.log" 2>&1

echo [%date% %time%] review >> "logs\task_review.log"
"%PYTHON%" run.py --review >> "logs\task_review.log" 2>&1
set "RC=%ERRORLEVEL%"

echo [%date% %time%] digest >> "logs\task_review.log"
"%PYTHON%" run.py --digest --digest-send >> "logs\task_review.log" 2>&1

echo [%date% %time%] --- review finished, exit code %RC% --- >> "logs\task_review.log"
exit /b %RC%
