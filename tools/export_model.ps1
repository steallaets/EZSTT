# One-time model download + conversion to OpenVINO IR (the only step that uses the network).
# Usage:  .\export_model.ps1                          # whisper-large-v3-turbo, INT8 (default)
#         .\export_model.ps1 -Model small             # faster, less accurate
#         .\export_model.ps1 -Model large-v3-turbo -WeightFormat int4
param(
    [ValidateSet("large-v3-turbo", "large-v3", "medium", "small", "base", "tiny")]
    [string]$Model = "large-v3-turbo",

    [ValidateSet("int8", "int4", "fp16")]
    [string]$WeightFormat = "int8"
)

$ErrorActionPreference = "Stop"
$repo = Split-Path $PSScriptRoot -Parent   # this script lives in tools/
$venv = Join-Path $repo ".venv-export"
$python = Join-Path $venv "Scripts\python.exe"

if (-not (Test-Path $python)) {
    Write-Host "Creating export venv (.venv-export) and installing pinned export dependencies..."
    py -3.12 -m venv $venv
    & $python -m pip install --disable-pip-version-check -r (Join-Path $PSScriptRoot "requirements-export.txt")
    if ($LASTEXITCODE -ne 0) { throw "pip install failed" }
}

$env:HF_HUB_DISABLE_TELEMETRY = "1"
$outDir = Join-Path $repo "models\whisper-$Model-$WeightFormat"

Write-Host "Exporting openai/whisper-$Model -> $outDir ($WeightFormat weights)..."
& $python -m optimum.commands.optimum_cli export openvino `
    --model "openai/whisper-$Model" `
    --weight-format $WeightFormat `
    $outDir
if ($LASTEXITCODE -ne 0) { throw "model export failed" }

$sizeMB = [math]::Round((Get-ChildItem $outDir -Recurse | Measure-Object Length -Sum).Sum / 1MB)
Write-Host ""
Write-Host "Done. Model IR: $outDir ($sizeMB MB)"
Write-Host "Point config.json at it:  `"model_dir`": `"models/whisper-$Model-$WeightFormat`""
Write-Host "The app never touches the network; you can delete .venv-export now if you like."
