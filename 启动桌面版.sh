#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"

if ! command -v python3 >/dev/null 2>&1; then
  echo "[x] 需要 Python 3.10+，请先安装。" >&2
  exit 1
fi

if ! python3 -c "import customtkinter" >/dev/null 2>&1; then
  echo "[i] 首次运行，安装依赖…"
  python3 -m pip install -r requirements.txt
fi

echo "[i] 启动桌面客户端…"
exec python3 gui.py
