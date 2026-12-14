# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for the EZSTT engine sidecar.
#
# onedir + console=True: stdio IS the IPC channel (the Tauri shell spawns it
# with CREATE_NO_WINDOW, so no console ever shows). The onedir output is
# copied into src-tauri/binaries/engine by scripts/build.ps1 and bundled as
# a Tauri resource directory.

from PyInstaller.utils.hooks import collect_all

datas, binaries, hiddenimports = [], [], []
for pkg in ("openvino", "openvino_genai", "openvino_tokenizers", "sounddevice"):
    d, b, h = collect_all(pkg)
    datas += d
    binaries += b
    hiddenimports += h

datas += [("ezstt/models_manifest.json", "ezstt")]

a = Analysis(
    ["main.py"],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=["tkinter"],  # the tkinter GUI is legacy; the shell is Tauri
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="rechnik-engine",
    console=True,
    icon="../src-tauri/icons/icon.ico",
    upx=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    upx=False,
    name="rechnik-engine",
)
