@echo off
chcp 65001 >nul
title B站提取小助手
cd /d "%~dp0"
echo 正在启动 B 站提取小助手,浏览器马上自己弹出来...
python "app.py"
pause
