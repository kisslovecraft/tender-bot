$ErrorActionPreference = 'Stop'

# Installs Tesseract (via winget when needed) and prepares a project-local
# tessdata folder with Russian + English models and the TSV output config.
# The bot uses Tesseract when it is available and silently falls back to the
# built-in Windows OCR otherwise.

$root = Split-Path $PSScriptRoot -Parent
$tessdata = Join-Path $root 'data\tessdata'
New-Item -ItemType Directory -Force $tessdata | Out-Null

function Find-Tesseract {
    $candidates = @(
        'C:\Program Files\Tesseract-OCR\tesseract.exe',
        'C:\Program Files (x86)\Tesseract-OCR\tesseract.exe',
        (Join-Path $env:LOCALAPPDATA 'Programs\Tesseract-OCR\tesseract.exe')
    )
    $fromPath = Get-Command tesseract -ErrorAction SilentlyContinue
    if ($fromPath) {
        $candidates = @($fromPath.Source) + $candidates
    }
    return $candidates | Where-Object { Test-Path $_ } | Select-Object -First 1
}

$exe = Find-Tesseract
if (-not $exe) {
    Write-Host 'Tesseract not found, installing with winget...'
    winget install --id UB-Mannheim.TesseractOCR -e --silent `
        --accept-package-agreements --accept-source-agreements `
        --disable-interactivity
    $exe = Find-Tesseract
}
if (-not $exe) {
    throw 'tesseract.exe was not found after installation. Install Tesseract manually: https://github.com/UB-Mannheim/tesseract/wiki'
}

$installDir = Split-Path $exe -Parent
$systemTessdata = Join-Path $installDir 'tessdata'

foreach ($name in @('eng', 'osd')) {
    $source = Join-Path $systemTessdata "$name.traineddata"
    $target = Join-Path $tessdata "$name.traineddata"
    if ((Test-Path $source) -and -not (Test-Path $target)) {
        Copy-Item $source $target -Force
    }
}

$russian = Join-Path $tessdata 'rus.traineddata'
if (-not (Test-Path $russian)) {
    Write-Host 'Downloading rus.traineddata (tessdata_best)...'
    Invoke-WebRequest `
        -Uri 'https://github.com/tesseract-ocr/tessdata_best/raw/main/rus.traineddata' `
        -OutFile $russian
}

# The "tsv" output mode is a config file, not a built-in flag.
foreach ($name in @('configs', 'tessconfigs')) {
    $source = Join-Path $systemTessdata $name
    $target = Join-Path $tessdata $name
    if ((Test-Path $source) -and -not (Test-Path $target)) {
        Copy-Item $source $target -Recurse -Force
    }
}

Write-Host ''
Write-Host "Tesseract: $exe"
Write-Host "Tessdata:  $tessdata"
& $exe --tessdata-dir $tessdata --list-langs
Write-Host ''
Write-Host 'Done. The bot will use Tesseract automatically.'
