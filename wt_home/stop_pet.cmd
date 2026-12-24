@echo off
title cicilia pet stop
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { ($_.Name -eq 'electron.exe' -and ($_.CommandLine -like '*wt_home*pet_app*' -or $_.CommandLine -like '*cicilia-pet*')) -or ($_.Name -eq 'python.exe' -and $_.CommandLine -like '*_brain.py*') } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
exit
