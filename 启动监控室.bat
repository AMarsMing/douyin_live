@echo off
chcp 65001 >nul
cd /d "%~dp0"
where python >nul 2>nul || (echo 没找到 Python，请先安装 Python 3 并勾选 Add to PATH & pause & exit /b)
start "" http://127.0.0.1:8787
python douyin_live_helper.py
pause
