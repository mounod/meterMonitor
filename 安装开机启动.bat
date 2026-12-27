@echo off
cd /d "%~dp0"
echo 正在校验配置并注册计划任务，请稍候...
echo.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0安装开机启动.ps1"
echo.
echo 退出代码：%errorlevel%（0 表示成功）
pause
