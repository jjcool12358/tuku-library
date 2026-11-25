@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在把本地提交同步到 GitHub...
echo.
git --git-dir=.gitstore --work-tree=. push origin main
echo.
if errorlevel 1 (
  echo [失败] 同步没有成功。
  echo 如果提示要登录 / 弹出浏览器，登录 GitHub 后再双击一次本文件。
  echo 如果提示网络错误，检查一下能不能打开 github.com。
) else (
  echo [成功] 已同步到 https://github.com/jjcool12358/tuku-library
)
echo.
pause
