# -*- mode: python ; coding: utf-8 -*-
"""
MC-OSM-Generator.spec —— Windows 桌面版 PyInstaller 打包配置。

默认单文件模式：
    pyinstaller --noconfirm --clean MC-OSM-Generator.spec
    产物：dist/MC-OSM-Generator.exe

切换单文件夹模式（启动更快，便于替换插件）：
    set MC_OSM_ONEFILE=0
    pyinstaller --noconfirm --clean MC-OSM-Generator.spec
    产物：dist/MC-OSM-Generator/MC-OSM-Generator.exe

说明：
1. customtkinter 的主题、字体和 assets 必须用 collect_data_files 收进来；
2. plugins 与 demo 目录按原目录结构放进 _MEIPASS / 单文件夹根目录；
3. GUI 入口是 gui.py，入口内已调用 multiprocessing.freeze_support()；
4. Windows 任务栏图标使用 assets/mc_osm.ico，文件不存在时自动退回默认图标。
"""

import os

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = os.path.abspath(SPECPATH)
ONEFILE = os.environ.get("MC_OSM_ONEFILE", "1").strip().lower() not in (
    "0", "false", "no", "off"
)

APP_NAME = "MC-OSM-Generator"
ICON_PATH = os.path.join(ROOT, "assets", "mc_osm.ico")

datas = []
datas += collect_data_files("customtkinter")

# 离线插件市场必须和 EXE 一起分发：
#   plugins/             官方插件源码 + config.json（参数 schema / 默认值）
#                        单文件模式在 _MEIPASS，首次启动由 gui.py 释放到 exe 同级
#   plugins.json         默认索引缓存（断网时 GUI 直接读取，不请求 GitHub）
PLUGIN_DIR = os.path.join(ROOT, "plugins")
PLUGIN_INDEX = os.path.join(ROOT, "plugins.json")
PLUGIN_CONFIG = os.path.join(PLUGIN_DIR, "config.json")
for required in (PLUGIN_DIR, PLUGIN_INDEX, PLUGIN_CONFIG):
    if not os.path.exists(required):
        raise SystemExit("PyInstaller 缺少插件市场离线资源：%s" % required)

datas += [
    (PLUGIN_DIR, "plugins"),
    (PLUGIN_INDEX, "."),
    (os.path.join(ROOT, "demo"), "demo"),
    (os.path.join(ROOT, "assets"), "assets"),
    (os.path.join(ROOT, "requirements.txt"), "."),
]

# 只收集实际存在的图标，避免没有美术资源时 PyInstaller 直接报错。
icon = ICON_PATH if os.path.exists(ICON_PATH) else None

hiddenimports = [
    "core",
    "translation",
    "PIL",
    "PIL._tkinter_finder",
    "PIL.Image",
    "PIL.ImageDraw",
    "PIL.ImageTk",
    "tkinter",
    "tkinter.ttk",
    "tkinter.filedialog",
    "tkinter.messagebox",
    "customtkinter",
    "psutil",
    "requests",
    "paramiko",
    "numpy",
    "rasterio",
]
hiddenimports += collect_submodules("customtkinter")

a = Analysis(
    ["gui.py"],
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
        console=False,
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
        console=False,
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
