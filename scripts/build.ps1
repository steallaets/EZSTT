# End-to-end release build: PyInstaller engine -> Tauri NSIS installer.
#   .\scripts\build.ps1
# Produces src-tauri\target\release\bundle\nsis\EZSTT_<version>_x64-setup.exe

$ErrorActionPreference = "Stop"
$repo = Split-Path $PSScriptRoot -Parent

# -- 0) version consistency (VERSION is the source of truth) -----------------
$version = (Get-Content "$repo\VERSION" -Raw).Trim()
$tauriVer = (Get-Content "$repo\src-tauri\tauri.conf.json" -Raw | ConvertFrom-Json).version
$pkgVer = (Get-Content "$repo\package.json" -Raw | ConvertFrom-Json).version
$cargoVer = ([regex]'(?m)^version = "(.+)"').Match((Get-Content "$repo\src-tauri\Cargo.toml" -Raw)).Groups[1].Value
$pyVer = ([regex]'__version__ = "(.+)"').Match((Get-Content "$repo\engine\ezstt\__init__.py" -Raw)).Groups[1].Value
if (@($tauriVer, $pkgVer, $cargoVer, $pyVer) -ne $version) {
    throw ("version mismatch: VERSION=$version tauri=$tauriVer npm=$pkgVer cargo=$cargoVer python=$pyVer" +
           " - run scripts\bump_version.ps1 $version")
}
Write-Host "== EZSTT $version =="

# -- 1) engine (PyInstaller onedir) -------------------------------------------
$python = "$repo\engine\.venv\Scripts\python.exe"
if (-not (Test-Path $python)) { throw "engine venv missing - see README dev setup" }
& $python -m PyInstaller --version *> $null
if ($LASTEXITCODE) {
    Write-Host "installing pyinstaller..."
    & $python -m pip install --disable-pip-version-check -r "$repo\engine\requirements-build.txt"
    if ($LASTEXITCODE) { throw "pip install pyinstaller failed" }
}
Write-Host "== building engine (PyInstaller) =="
Push-Location "$repo\engine"
try {
    & $python -m PyInstaller ezstt-engine.spec --distpath dist --workpath build --noconfirm
    if ($LASTEXITCODE) { throw "PyInstaller failed" }
} finally { Pop-Location }

# -- 2) engine smoke test (CPU: catches missing DLLs/data in the bundle) ------
Write-Host "== engine smoke test =="
$smokeModel = "$repo\models\whisper-base-int8"
if (Test-Path $smokeModel) {
    & "$repo\engine\dist\ezstt-engine\ezstt-engine.exe" --transcribe "$repo\tests\test_phrase.wav" `
        --model-dir $smokeModel --device CPU
    if ($LASTEXITCODE) { throw "engine smoke test failed" }
} else {
    Write-Warning "models\whisper-base-int8 not present - skipping smoke test"
}

# -- 3) stage engine into Tauri resources -------------------------------------
Write-Host "== staging engine into src-tauri\binaries =="
robocopy "$repo\engine\dist\ezstt-engine" "$repo\src-tauri\binaries\engine" /MIR /NFL /NDL /NJH /NJS | Out-Null
if ($LASTEXITCODE -ge 8) { throw "robocopy failed ($LASTEXITCODE)" }

# -- 4) Tauri build (frontend + Rust + NSIS bundle) ----------------------------
Write-Host "== tauri build =="
$env:PATH = "$env:USERPROFILE\.cargo\bin;$env:PATH"
Push-Location $repo
try {
    npm run tauri build
    if ($LASTEXITCODE) { throw "tauri build failed" }
} finally { Pop-Location }

$setup = Get-ChildItem "$repo\src-tauri\target\release\bundle\nsis\*-setup.exe" |
    Sort-Object LastWriteTime | Select-Object -Last 1
Write-Host ""
Write-Host "installer: $($setup.FullName) ($([math]::Round($setup.Length / 1MB)) MB)"
