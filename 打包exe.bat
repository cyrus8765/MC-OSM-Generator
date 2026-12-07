@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo [1/3] 检查 Python...
python --version >nul 2>&1
if errorlevel 1 (
  echo 没有找到 Python，请先装 Python 3.11 并勾选 Add to PATH
  pause ^& exit /b 1
)
echo [2/3] 安装依赖...
python -m pip install -r requirements.txt pyinstaller --quiet
echo [3/3] 开始打包（大约 2-5 分钟）...
pyinstaller --noconfirm build_exe.spec
if errorlevel 1 (
  echo 打包失败，看上面红字
  pause ^& exit /b 1
)
echo.
echo 完成：dist\MC-OSM-Generator.exe
explorer dist
pause
