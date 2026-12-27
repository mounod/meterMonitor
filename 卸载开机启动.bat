@echo off
schtasks /End /TN "宿舍电费监控" >nul 2>&1
schtasks /Delete /TN "宿舍电费监控" /F
pause
