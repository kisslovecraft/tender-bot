@echo off
setlocal
cd /d "%~dp0"
set "ISCC=%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" set "ISCC=C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" set "ISCC=C:\Program Files\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" (
    echo [ERROR] Inno Setup 6 not found.
    echo Install it with: winget install --id JRSoftware.InnoSetup --exact
    pause
    exit /b 1
)

set "VERSION=%~1"
if "%VERSION%"=="" (
    ".venv\Scripts\python.exe" -c "from tender_bot import __version__; print(__version__)" > "%TEMP%\tenderbot_version.txt"
    set /p VERSION=<"%TEMP%\tenderbot_version.txt"
    del "%TEMP%\tenderbot_version.txt" >nul 2>&1
)
if "%VERSION%"=="" (
    echo [ERROR] Could not determine the version.
    pause
    exit /b 1
)

echo Staging runtime files ...
".venv\Scripts\python.exe" tools\stage_install.py --out "dist\installer_src"
if errorlevel 1 (
    echo [ERROR] Could not stage the runtime files.
    pause
    exit /b 1
)

echo Building TenderBotSetup-%VERSION%.exe ...
"%ISCC%" /DAppVersion=%VERSION% "installer\tenderbot.iss"
if errorlevel 1 (
    echo [ERROR] Inno Setup failed.
    pause
    exit /b 1
)
echo.
echo Built: dist\TenderBotSetup-%VERSION%.exe
if not defined TENDERBOT_NO_PAUSE pause
exit /b 0
