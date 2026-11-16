@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

echo ============================================================
echo  tender_bot installation
echo ============================================================
echo.

where python >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python was not found in PATH.
    echo Install Python 3.10+ from https://www.python.org/downloads/windows/
    echo During installation check "Add python.exe to PATH".
    pause
    exit /b 1
)

python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)"
if errorlevel 1 (
    echo [ERROR] Python 3.10 or newer is required.
    python --version
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo [1/4] Creating virtual environment .venv ...
    python -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Failed to create .venv.
        pause
        exit /b 1
    )
) else (
    echo [1/4] Virtual environment .venv already exists.
)

set "PYTHON=.venv\Scripts\python.exe"

echo [2/4] Updating pip ...
"%PYTHON%" -m pip install --upgrade pip --quiet --disable-pip-version-check
if errorlevel 1 (
    echo [WARNING] Could not update pip, continuing.
)

echo [3/4] Installing dependencies ...
"%PYTHON%" -m pip install -r requirements.txt --disable-pip-version-check
if errorlevel 1 (
    echo [ERROR] Failed to install dependencies.
    pause
    exit /b 1
)

echo [4/4] Creating directories and config file ...
if not exist data mkdir data
if not exist logs mkdir logs
if not exist reports mkdir reports
if not exist config.env (
    copy /Y config.example.env config.env >nul
    echo Created config.env from config.example.env.
    echo Fill in TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.
) else (
    echo config.env already exists, not overwriting.
)

echo.
echo ============================================================
echo  Installation complete.
echo.
echo  Next steps:
echo   1. Set LLAMACPP_EXECUTABLE and LLAMACPP_MODEL_PATH in config.env.
echo   2. Download the GGUF model (gemma-4-E4B-it-Q4_0) if needed.
echo   3. Review other settings in config.env.
echo   4. Run check.bat
echo   5. Run one cycle: run_once.bat --no-telegram
echo ============================================================
pause
