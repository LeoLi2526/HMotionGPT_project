@echo off
setlocal
cd /d "%~dp0"
for /f %%i in ('powershell.exe -NoProfile -Command "Get-Date -Format yyyyMMdd_HHmmss"') do set "stamp=%%i"
if not defined stamp exit /b 1
set "log=data\nano_markers\%stamp%.jsonl"
echo Nano marker log: %log%
echo Start the camera first. Press Space to mark the start, Space again to mark the end. Esc exits.
".venv\Scripts\python.exe" scripts\nano_sync.py mark --log "%log%"
if errorlevel 1 pause
