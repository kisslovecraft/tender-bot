@echo off
setlocal

schtasks /Query /TN "TenderBot" >nul 2>&1
if errorlevel 1 (
    echo Task "TenderBot" not found.
    pause
    exit /b 0
)

schtasks /Delete /TN "TenderBot" /F
if errorlevel 1 (
    echo [ERROR] Failed to delete the task.
    pause
    exit /b 1
)

echo Task "TenderBot" deleted.
pause
