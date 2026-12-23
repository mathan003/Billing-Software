@echo off
title MathanHub POS Windows Desktop App
cd /d "%~dp0"

echo ========================================================
echo   Launching MathanHub POS Windows Desktop App
echo   Engine: Local SQLite Cache + Background Auto-Sync
echo ========================================================

:: Unblock any downloaded files
powershell -NoProfile -Command "Get-ChildItem -Path '%~dp0' -Include *.exe,*.bat,*.py -Recurse -ErrorAction SilentlyContinue | Unblock-File -ErrorAction SilentlyContinue" >nul 2>&1

cd /d "%~dp0windows_app"
python app.py
pause
