@echo off
cd /d "%~dp0"
if exist "reports\latest.html" (
    start "" "reports\latest.html"
) else (
    echo Report not found. Run run_once.bat first.
    pause
)
