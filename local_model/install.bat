@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0.."
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "TENDERBOT_NO_PAUSE=1"

echo ============================================================
echo  TenderBot - локальный модуль (отдельная продажа)
echo ============================================================
echo.

if not exist ".venv\Scripts\python.exe" (
    echo [1/3] Базовые зависимости...
    call install.bat
    if errorlevel 1 goto fail
) else (
    echo [1/3] .venv уже есть.
)

echo.
echo [2/3] llama.cpp и модели Gemma + Qwen...
powershell -NoProfile -ExecutionPolicy Bypass -File "scripts\install_llama.ps1" -WriteConfig
if errorlevel 1 goto fail
powershell -NoProfile -ExecutionPolicy Bypass -File "scripts\install_models.ps1" -WriteConfig -WithQwen
if errorlevel 1 goto fail

echo.
echo [3/3] Переключаю config.env на локальную модель...
".venv\Scripts\python.exe" tools\enable_local_model.py --enable %*
if errorlevel 1 goto fail

echo.
echo Локальный модуль установлен.
echo   Проверка: .venv\Scripts\python.exe run.py --check
echo   Разбор:   .venv\Scripts\python.exe run.py --review
echo   Облако:   local_model\disable.bat
exit /b 0

:fail
echo.
echo [ERROR] Установка локального модуля не завершена. Исправьте ошибку и повторите.
exit /b 1
