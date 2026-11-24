@echo off
chcp 65001 >nul
cd /d "%~dp0"

rem 优先使用项目自带运行时，不依赖系统 Python 装在哪
set "RT=%~dp0..\.runtime"

if exist "%RT%\python\python.exe" goto run_local

where python >nul 2>&1
if not errorlevel 1 goto run_system

echo 未找到可用的 Python，请确认 .runtime 目录存在。
pause
exit /b 1

:run_local
set "PYTHONPATH=%RT%\site;%RT%\site\win32;%RT%\site\win32\lib;%RT%\site\pythonwin"
set "PY=%RT%\python\python.exe"
goto go

:run_system
set "PY=python"

:go
echo 正在启动结构图库...
rem 浏览器由 app.py 自己打开（只开一次），这里不要再 start，否则会多开页面
"%PY%" app.py
if errorlevel 1 pause
