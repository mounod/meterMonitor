@echo off
rem Keep this file ASCII-only and do not switch code page:
rem cmd mis-parses batch files when chcp 65001 is combined with non-ASCII text.
cd /d "%~dp0"
py -3 meter_monitor.py
