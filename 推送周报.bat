@echo off
rem Keep this file ASCII-only: multibyte text together with chcp can break cmd batch parsing.
cd /d "%~dp0"
py -3 meter_monitor.py --send-report
echo.
echo Exit code: %errorlevel%
pause
