@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0.."
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

if not exist ".venv\Scripts\python.exe" (
    echo Нет .venv — сначала запустите install_all.bat.
    exit /b 1
)

".venv\Scripts\python.exe" tools\enable_local_model.py --disable
exit /b %ERRORLEVEL%
