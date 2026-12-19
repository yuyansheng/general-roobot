@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\start_components.ps1" qq
if errorlevel 1 pause
pause
