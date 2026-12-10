# -*- mode: python ; coding: utf-8 -*-
"""
cli.spec —— MC-OSM-CLI 纯命令行版 PyInstaller 打包配置。

默认单文件模式：
    pyinstaller --noconfirm --clean cli.spec
    产物：dist/MC-OSM-CLI.exe

切换单文件夹模式：
    set MC_OSM_CLI_ONEFILE=0
    pyinstaller --noconfirm --clean cli.spec
    产物：dist/MC-OSM-CLI/MC-OSM-CLI.exe
"""

import os

from PyInstaller.utils.hooks import collect_data_files

ROOT = os.path.abspath(SPECPATH)
ONEFILE = os.environ.get("MC_OSM_CLI_ONEFILE", "1").strip().lower() not in (
    "0", "false", "no", "off"
)

APP_NAME = "MC-OSM-CLI"
ICON_PATH = os.path.join(ROOT, "assets", "mc_osm.ico")
icon = ICON_PATH if os.path.exists(ICON_PATH) else None

datas = [
    (os.path.join(ROOT, "plugins"), "plugins"),
    (os.path.join(ROOT, "plugins.json"), "."),
    (os.path.join(ROOT, "requirements.txt"), "."),
]
datas += collect_data_files("rasterio")

hiddenimports = [
    "core",
    "translation",
    "PIL",
    "PIL.Image",
    "requests",
    "numpy",
    "rasterio",
]

a = Analysis(
    ["cli.py"],
    pathex=[ROOT],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "streamlit",
        "streamlit_folium",
        "folium",
        "fastapi",
        "uvicorn",
        "customtkinter",
        "tkinter",
        "psutil",
        "paramiko",
        "pytest",
    ],
    noarchive=False,
)

pyz = PYZ(a.pure)

if ONEFILE:
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        [],
        name=APP_NAME,
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=True,
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
        icon=icon,
    )
else:
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name=APP_NAME,
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=True,
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
        icon=icon,
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.datas,
        strip=False,
        upx=False,
        name=APP_NAME,
    )
