@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\start_components.ps1" bot
if errorlevel 1 pause
pause
