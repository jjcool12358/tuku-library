@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在启动结构图库...
start "" http://127.0.0.1:8766
python app.py
pause
