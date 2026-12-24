@echo off
title cicilia pet
cd /d D:\xunlian\wt_home
start "" /min D:\PYTHON\python.exe -I -X utf8 D:\xunlian\wt_home\_brain.py --interval-min 8 --interval-max 20 --reflect-every 2 --look --no-tts
timeout /t 3 /nobreak >nul
start "" "F:\bot\cicilia-agent\frontend\node_modules\electron\dist\electron.exe" D:\xunlian\wt_home\pet_app
exit
