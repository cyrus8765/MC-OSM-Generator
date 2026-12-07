# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：把 gui.py（CustomTkinter 桌面版）打成单文件 exe。

用法（Windows，仓库根目录）：
    pip install -r requirements.txt pyinstaller
    pyinstaller --noconfirm build_exe.spec
产物：dist/MC-OSM-Generator.exe
"""

from PyInstaller.utils.hooks import collect_data_files

datas = collect_data_files("customtkinter")

a = Analysis(
    ["gui.py"],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=["PIL._tkinter_finder", "tkinter", "tkinter.ttk", "tkinter.filedialog"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["streamlit", "folium", "streamlit_folium", "fastapi", "uvicorn", "rasterio"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="MC-OSM-Generator",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
