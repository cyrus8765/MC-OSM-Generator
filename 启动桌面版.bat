@echo off
chcp 65001 >nul
title MC-OSM-Generator 桌面版
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
  echo [x] 没找到 python。请先安装 Python 3.10+，安装时勾选 "Add python.exe to PATH"。
  pause
  exit /b 1
)

python -c "import customtkinter" >nul 2>nul
if errorlevel 1 (
  echo [i] 首次运行，正在安装依赖，请稍候...
  python -m pip install -r requirements.txt
  if errorlevel 1 (
    echo [x] 依赖安装失败，请检查网络或手动执行：python -m pip install -r requirements.txt
    pause
    exit /b 1
  )
)

echo [i] 启动桌面客户端...
python gui.py
if errorlevel 1 pause
