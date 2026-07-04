# Set the project version everywhere it is recorded.
#   .\scripts\bump_version.ps1 1.1.0
param([Parameter(Mandatory = $true)][string]$Version)

$ErrorActionPreference = "Stop"
if ($Version -notmatch '^\d+\.\d+\.\d+$') { throw "not a semver: $Version" }
$repo = Split-Path $PSScriptRoot -Parent

Set-Content "$repo\VERSION" $Version

$conf = "$repo\src-tauri\tauri.conf.json"
(Get-Content $conf -Raw) -replace '"version": "\d+\.\d+\.\d+"', "`"version`": `"$Version`"" |
    Set-Content $conf -NoNewline

$cargo = "$repo\src-tauri\Cargo.toml"
$text = Get-Content $cargo -Raw
$text = [regex]::new('(?m)^version = "\d+\.\d+\.\d+"').Replace($text, "version = `"$Version`"", 1)
Set-Content $cargo $text -NoNewline

$pkg = "$repo\package.json"
(Get-Content $pkg -Raw) -replace '"version": "\d+\.\d+\.\d+"', "`"version`": `"$Version`"" |
    Set-Content $pkg -NoNewline

$init = "$repo\engine\ezstt\__init__.py"
(Get-Content $init -Raw) -replace '__version__ = "\d+\.\d+\.\d+"', "__version__ = `"$Version`"" |
    Set-Content $init -NoNewline

Write-Host "version set to $Version in VERSION, tauri.conf.json, Cargo.toml, package.json, __init__.py"
Write-Host "note: Cargo.lock updates on the next build"
