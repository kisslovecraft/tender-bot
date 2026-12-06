@echo off
setlocal
cd /d "%~dp0"

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\install_v2_tasks.ps1"
if errorlevel 1 (
    echo [ERROR] Failed to create v2 scheduled tasks.
    pause
    exit /b 1
)

echo.
echo Task details:
schtasks /Query /TN "TenderBotCollect" /V /FO LIST
schtasks /Query /TN "TenderBotReview" /V /FO LIST
echo.
echo To remove the tasks, run remove_task.bat
pause
