@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

echo ============================================================
echo  tender_bot installation
echo ============================================================
echo.

set "PYTHON_OK=0"
python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
if not errorlevel 1 set "PYTHON_OK=1"
if "%PYTHON_OK%"=="1" goto python_ready

echo Python 3.10+ not found. Installing Python 3.12 via winget ...
where winget >nul 2>&1
if errorlevel 1 goto python_missing
winget install --id Python.Python.3.12 --exact --source winget --silent ^
    --accept-package-agreements --accept-source-agreements --disable-interactivity
if errorlevel 1 echo [WARNING] winget could not install Python automatically.

set "PYTHON_EXE="
for /d %%D in ("%LocalAppData%\Programs\Python\Python3*") do if exist "%%D\python.exe" set "PYTHON_EXE=%%D\python.exe"
if not defined PYTHON_EXE for /d %%D in ("C:\Program Files\Python3*") do if exist "%%D\python.exe" set "PYTHON_EXE=%%D\python.exe"
if not defined PYTHON_EXE goto python_missing
for %%P in ("%PYTHON_EXE%") do set "PATH=%%~dpP;%PATH%"
"%PYTHON_EXE%" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
if errorlevel 1 goto python_missing
echo Python installed: %PYTHON_EXE%
goto python_ready

:python_missing
echo [ERROR] Python 3.10+ is required.
echo Install Python from https://www.python.org/downloads/windows/
echo During installation check "Add python.exe to PATH".
if not defined TENDERBOT_NO_PAUSE pause
exit /b 1

:python_ready

if not exist ".venv\Scripts\python.exe" (
    echo [1/4] Creating virtual environment .venv ...
    python -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Failed to create .venv.
        if not defined TENDERBOT_NO_PAUSE pause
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
    if not defined TENDERBOT_NO_PAUSE pause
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
if not exist criteria.txt if exist criteria.example.txt (
    copy /Y criteria.example.txt criteria.txt >nul
    echo Created criteria.txt from criteria.example.txt.
)

echo.
echo ============================================================
echo  Installation complete.
echo.
echo  Next steps:
echo   1. Set DEEP_AI_URL, DEEP_AI_KEY and DEEP_MODEL_NAME in config.env.
echo   2. Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.
echo   3. Run check.bat
echo   4. Run one cycle: run_once.bat --no-telegram
echo   5. Local model add-on (separately sold): local_model\install.bat
echo ============================================================
if not defined TENDERBOT_NO_PAUSE pause
