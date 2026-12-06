param(
    [switch]$SkipGemma,
    [switch]$WithQwen,
    [switch]$WriteConfig
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$python = Join-Path $root ".venv\Scripts\python.exe"

if (-not (Test-Path $python)) {
    Write-Host "Сначала запустите install.bat: нет .venv\Scripts\python.exe" -ForegroundColor Red
    exit 1
}

$oldPreference = $ErrorActionPreference
$ErrorActionPreference = "Continue"
& $python -c "import huggingface_hub" 2>&1 | Out-Null
$hasHub = ($LASTEXITCODE -eq 0)
$ErrorActionPreference = $oldPreference
if (-not $hasHub) {
    Write-Host "Устанавливаю huggingface_hub ..."
    & $python -m pip install --upgrade huggingface_hub
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

$arguments = @("tools\download_models.py")
if ($SkipGemma) { $arguments += "--skip-gemma" }
if ($WithQwen) { $arguments += "--with-qwen" }
if ($WriteConfig) { $arguments += "--write-config" }

& $python @arguments
exit $LASTEXITCODE
