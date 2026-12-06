@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\install_llama.ps1" %*
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" echo llama.cpp install failed, code %RC%.
pause
exit /b %RC%
