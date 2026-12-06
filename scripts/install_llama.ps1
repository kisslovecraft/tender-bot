param(
    [string]$Backend = "auto",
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

$arguments = @("tools\install_llama.py", "--backend", $Backend)
if ($WriteConfig) { $arguments += "--write-config" }

$msvcp = Join-Path $env:SystemRoot "System32\msvcp140.dll"
if (-not (Test-Path $msvcp)) {
    Write-Host "Устанавливаю Microsoft Visual C++ Redistributable (x64) ..."
    $tempDir = $env:TEMP
    if (-not $tempDir) { $tempDir = Join-Path $env:USERPROFILE "AppData\Local\Temp" }
    if (-not (Test-Path $tempDir)) { $tempDir = "C:\Windows\Temp" }
    $redist = Join-Path $tempDir "vc_redist.x64.exe"
    try {
        Invoke-WebRequest -Uri "https://aka.ms/vs/17/release/vc_redist.x64.exe" -OutFile $redist -UseBasicParsing
        $process = Start-Process -FilePath $redist -ArgumentList "/install", "/quiet", "/norestart" -Verb RunAs -Wait -PassThru
        if ($process.ExitCode -notin @(0, 1638, 3010)) {
            Write-Host "VCRedist вернул код $($process.ExitCode)." -ForegroundColor Yellow
        }
    } catch {
        Write-Host "Не удалось установить VCRedist: $_" -ForegroundColor Yellow
        Write-Host "Установите его вручную: https://aka.ms/vs/17/release/vc_redist.x64.exe"
    }
}

& $python @arguments
exit $LASTEXITCODE
