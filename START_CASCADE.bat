@echo off
cd /d "%~dp0"
title CASCADE Dashboard
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "$p=Get-CimInstance Win32_Process ^| Where-Object { $_.Name -match '^python(.exe)?$' -and $_.CommandLine -match '(?i)-m\s+cascade\.web' }; $p ^| ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }" >nul 2>&1
timeout /t 1 /nobreak >nul
if exist "%~dp0.venv\Scripts\python.exe" (
  "%~dp0.venv\Scripts\python.exe" -m cascade.web
) else (
  py -3.11 -m cascade.web 2>nul || python -m cascade.web
)
if errorlevel 1 (
  echo.
  echo CASCADE could not start. Install Python 3.11 or newer and try again.
  pause
)
