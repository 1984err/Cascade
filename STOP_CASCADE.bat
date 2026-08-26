@echo off
title Stop CASCADE Dashboard
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "$p=Get-CimInstance Win32_Process | Where-Object { $_.Name -match '^python(.exe)?$' -and $_.CommandLine -match '(?i)-m\s+cascade\.web' }; $p | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }; Write-Host ('Stopped ' + $p.Count + ' CASCADE process(es).')"
timeout /t 2 /nobreak >nul
