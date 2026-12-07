@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHON=.venv\Scripts\python.exe"
set "PYTHONW=.venv\Scripts\pythonw.exe"
if not exist "%PYTHON%" set "PYTHON=python"
if not exist "%PYTHONW%" set "PYTHONW=%PYTHON%"

"%PYTHON%" -c "import tkinter" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python without tkinter. Reinstall Python with the "tcl/tk" component.
    pause
    exit /b 1
)

if not exist "config.env" (
    echo [ERROR] config.env not found. Run install.bat first.
    pause
    exit /b 1
)

start "" "%PYTHONW%" run.py --gui
exit /b 0
