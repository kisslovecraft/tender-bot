@echo off
setlocal
cd /d "%~dp0"

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\install_task.ps1"
if errorlevel 1 (
    echo [ERROR] Failed to create the scheduled task.
    pause
    exit /b 1
)

echo.
echo Task details:
schtasks /Query /TN "TenderBot" /V /FO LIST
echo.
schtasks /Query /TN "TenderBotRepass" /V /FO LIST
echo.
echo To remove the tasks, run remove_task.bat
pause
