@echo off
setlocal
chcp 65001 >nul

rem Qwen4-35B-A3B UD-IQ4_XS, split into two shards.
rem llama.cpp loads the second shard automatically from the same folder.
set "SERVER=C:\models\llama-b13023-cuda13\llama-server.exe"
set "MODEL=C:\models\Qwen4-35B-A3B\UD-IQ4_XS\Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf"
set "MTP=C:\models\Qwen4-35B-A3B\MTP\mtp-Qwen4-35B-A3B-Q8_0.gguf"
set "PORT=8082"

if not exist "%SERVER%" (
    echo llama-server not found: %SERVER%
    echo Run install_llama.bat or edit SERVER in this file.
    pause
    exit /b 1
)
if not exist "%MODEL%" (
    echo Model not found: %MODEL%
    echo Download it: python tools\download_models.py --qwen4
    pause
    exit /b 1
)

"%SERVER%" ^
  -m "%MODEL%" ^
  --load-mode mmap --lazy-mode on ^
  -ot "per_layer_token_embd=CPU" ^
  -ngl 999 -ncmoe 34 --moe-cache-mib 2048 ^
  -t 6 -fa on -c 32768 ^
  --cache-type-k q8_0 --cache-type-v q8_0 ^
  --spec-type draft-mtp --spec-draft-model "%MTP%" --spec-draft-n-max 2 ^
  --temp 1.0 --top-p 0.95 --top-k 20 --min-p 0.00 ^
  --host 127.0.0.1 --port %PORT%

endlocal
