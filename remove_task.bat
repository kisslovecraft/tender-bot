@echo off
setlocal

set "FAILED="
for %%T in ("TenderBot" "TenderBotRepass" "TenderBotWorker" "TenderBotCollect" "TenderBotReview") do (
    schtasks /Query /TN %%~T >nul 2>&1
    if errorlevel 1 (
        echo Task %%~T not found.
    ) else (
        schtasks /Delete /TN %%~T /F
        if errorlevel 1 (
            echo [ERROR] Failed to delete task %%~T.
            set "FAILED=1"
        ) else (
            echo Task %%~T deleted.
        )
    )
)

if defined FAILED (
    pause
    exit /b 1
)
pause