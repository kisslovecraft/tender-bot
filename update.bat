@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHON=.venv\Scripts\python.exe"
if not exist "%PYTHON%" set "PYTHON=python"
set "RC="

echo Stopping TenderBot tasks ...
for %%T in (TenderBotCollect TenderBotReview TenderBotDigestLive) do schtasks /End /TN "%%T" >nul 2>&1

"%PYTHON%" run.py --update %*
if errorlevel 1 set "RC=1"
if defined RC goto restart

echo.
echo Installing dependencies ...
"%PYTHON%" -m pip install -r requirements.txt --disable-pip-version-check --quiet
if errorlevel 1 echo [warning] pip install failed, run install.bat before the next cycle.

echo.
echo Checking the installation ...
"%PYTHON%" run.py --check

:restart
echo.
echo Starting TenderBot tasks ...
for %%T in (TenderBotCollect TenderBotReview TenderBotDigestLive) do schtasks /Run /TN "%%T" >nul 2>&1
echo.
if defined RC (
    echo [ERROR] Update was not applied. The previous version is still in place.
) else (
    echo Update finished. If --check reported problems, roll back with:
    echo   "%PYTHON%" run.py --update-rollback
)
if not defined TENDERBOT_NO_PAUSE pause
exit /b %RC%
