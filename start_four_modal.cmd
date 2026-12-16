@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Python environment missing. See docs\FOUR_MODAL_WORKSTATION.md
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -X utf8 scripts\four_modal.py %*
if errorlevel 1 (
  echo Failed to open HMotion. See docs\FOUR_MODAL_WORKSTATION.md
  pause
  exit /b 1
)
exit /b 0
