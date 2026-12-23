@echo off
title Create MathanHub POS Desktop Shortcut
cd /d "%~dp0"
echo [*] Creating Desktop Shortcuts for MathanHub POS / SmartBillingPOS...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0create_shortcuts.ps1"
echo.
echo [✓] Done! Desktop shortcuts created successfully. You can now start the software directly from your Desktop or application folder.
pause
