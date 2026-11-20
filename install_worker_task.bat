@echo off
setlocal
cd /d "%~dp0"

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\install_worker_task.ps1"
if errorlevel 1 (
    echo [ERROR] Failed to create the worker scheduled task.
    pause
    exit /b 1
)

echo.
echo Task details:
schtasks /Query /TN "TenderBotWorker" /V /FO LIST
echo.
echo To remove the task, run remove_task.bat
pause
