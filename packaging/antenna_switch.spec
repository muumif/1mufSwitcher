# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the 1mufSwitcher desktop client.

Build with: pyinstaller packaging/antenna_switch.spec
Produces a windowed onedir build on both platforms: dist/1mufSwitcher/
(1mufSwitcher.exe + _internal/) on Windows, which installer/1mufSwitcher.iss
then wraps into a setup exe, and a .app bundle on macOS
(dist/1mufSwitcher.app). No custom icon is set --
add one under packaging/ and pass icon=... to EXE/BUNDLE below if needed.
"""

import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_submodules

client_dir = Path(SPECPATH).resolve().parent / "client"

datas = []
binaries = []
hiddenimports = []

# customtkinter ships its theme JSON/assets as package data, not just .py
# files -- collect_all pulls those in alongside the module itself.
ctk_datas, ctk_binaries, ctk_hiddenimports = collect_all("customtkinter")
datas += ctk_datas
binaries += ctk_binaries
hiddenimports += ctk_hiddenimports

# pynput picks its backend submodule (pynput.keyboard._darwin/_win32/_xorg,
# same for mouse) at runtime based on the OS, which static analysis misses.
hiddenimports += collect_submodules("pynput")

a = Analysis(
    [str(client_dir / "antenna_switch_client.py")],
    pathex=[str(client_dir)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)

# Onedir (EXE + COLLECT) on both platforms, never onefile:
# - macOS: a .app bundle is inherently a directory, and PyInstaller >=6
#   deprecates (v7 will error on) combining onefile with a windowed BUNDLE.
# - Windows: a onefile exe re-extracts its whole bundle (Python, Tcl/Tk,
#   customtkinter, ...) to %TEMP% on every launch, with antivirus scanning
#   each file -- most of the startup time. The Inno Setup installer
#   (installer/1mufSwitcher.iss) does that extraction once, at install time.
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="1mufSwitcher",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="1mufSwitcher",
)

if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name="1mufSwitcher.app",
        bundle_identifier="com.muumif.onemufswitcher",
    )
