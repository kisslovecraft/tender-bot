@echo off
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "TENDERBOT_NO_PAUSE=1"

set "DRY=0"
set "NO_PAUSE="
set "CHECK_FAILED="
set "LOCAL="
set "TASKS="
set "CLIENT="

:parse
if "%~1"=="" goto parsed
if /i "%~1"=="/?" goto usage
if /i "%~1"=="/dry-run" set "DRY=1"
if /i "%~1"=="/no-pause" set "NO_PAUSE=1"
if /i "%~1"=="/local-model" set "LOCAL=yes"
if /i "%~1"=="/models:full" set "LOCAL=yes"
if /i "%~1"=="/models:gemma" set "LOCAL=yes"
if /i "%~1"=="/llama:yes" set "LOCAL=yes"
if /i "%~1"=="/models:skip" set "LOCAL="
if /i "%~1"=="/llama:no" set "LOCAL="
if /i "%~1"=="/tasks:yes" set "TASKS=yes"
if /i "%~1"=="/tasks:no" set "TASKS=no"
if /i "%~1"=="/client:yes" set "CLIENT=yes"
if /i "%~1"=="/client:no" set "CLIENT=no"
shift
goto parse

:usage
echo Usage: install_all.bat [options]
echo.
echo   /dry-run          show the plan without changing anything
echo   /no-pause         do not wait for a key press at the end
echo   /local-model      install the separately sold local model add-on
echo   /models:full      same as /local-model (kept for old scripts)
echo   /models:skip      cloud only, do not install local models
echo   /llama:yes^|no     install llama.cpp or not
echo   /client:yes^|no    run --init-client or not
echo   /tasks:yes^|no     register Windows scheduled tasks or not
echo.
echo Without options TenderBot installs in cloud mode: no llama.cpp, no GGUF.
echo Local model: local_model\install.bat (or /local-model).
exit /b 0

:parsed
echo ============================================================
echo  TenderBot 1.6.0 - installation
echo ============================================================
echo.
if defined LOCAL (
    echo  Mode: cloud + local module
) else (
    echo  Mode: cloud (default)
)

echo [1/6] Python, virtual environment and dependencies
if "%DRY%"=="1" (
    echo   [dry-run] install.bat
) else (
    call install.bat
    if errorlevel 1 goto fail
)

echo.
echo [2/6] Machine diagnostics
if "%DRY%"=="1" (
    echo   [dry-run] run.py --doctor
) else (
    ".venv\Scripts\python.exe" run.py --doctor
)

echo.
echo [3/6] Local model add-on
if defined LOCAL (
    if "%DRY%"=="1" (
        echo   [dry-run] local_model\install.bat
    ) else (
        call local_model\install.bat
        if errorlevel 1 goto fail
    )
) else (
    echo   skipped: cloud mode, local models are not downloaded
    echo   enable later: local_model\install.bat
)

echo.
echo [4/6] Company profile
if not defined CLIENT (
    choice /C YN /N /M "  Configure company profile now (--init-client)? [Y/N] "
    if errorlevel 2 (set "CLIENT=no") else (set "CLIENT=yes")
)
if /i "%CLIENT%"=="yes" (
    if "%DRY%"=="1" (
        echo   [dry-run] run.py --init-client
    ) else (
        ".venv\Scripts\python.exe" run.py --init-client
        if errorlevel 1 goto fail
    )
) else (
    echo   skipped
)

echo.
echo [5/6] Scheduled tasks
if not defined TASKS (
    choice /C YN /N /M "  Register Windows scheduled tasks? [Y/N] "
    if errorlevel 2 (set "TASKS=no") else (set "TASKS=yes")
)
if /i "%TASKS%"=="yes" (
    if "%DRY%"=="1" (
        echo   [dry-run] scripts\install_v2_tasks.ps1
    ) else (
        powershell -NoProfile -ExecutionPolicy Bypass -File "scripts\install_v2_tasks.ps1"
        if errorlevel 1 goto fail
    )
) else (
    echo   skipped
)

echo.
echo [6/6] Final check
if "%DRY%"=="1" (
    echo   [dry-run] run.py --check
) else (
    ".venv\Scripts\python.exe" run.py --check
    if errorlevel 1 (
        set "CHECK_FAILED=1"
        echo.
        echo   [warning] --check found gaps: this is normal before config.env is filled.
        echo       Fill DEEP_AI_URL / DEEP_AI_KEY / DEEP_MODEL_NAME and run check.bat.
    )
)

echo.
echo ============================================================
if defined CHECK_FAILED (
    echo  Installation finished with warnings.
) else (
    echo  Installation finished.
)
echo.
echo  Next steps:
echo    1. Put TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID into config.env.
echo    2. Put the cloud model URL/key/name into config.env (DEEP_AI_*).
echo    3. Run: .venv\Scripts\python.exe run.py --digest --digest-send
echo    4. Support bundle: doctor.bat
echo ============================================================
if not defined NO_PAUSE if "%DRY%"=="0" pause
exit /b 0

:fail
echo.
echo [ERROR] A step failed. Fix the message above and run install_all.bat again.
if not defined NO_PAUSE if "%DRY%"=="0" pause
exit /b 1
