# Run the EZSTT engine from source (dev loop, console status view). Extra
# args pass through, e.g.  .\scripts\dev.ps1 --list-devices
$repo = Split-Path $PSScriptRoot -Parent
& (Join-Path $repo "engine\.venv\Scripts\python.exe") (Join-Path $repo "engine\main.py") @args
