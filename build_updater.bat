@echo off
echo =====================================================================
echo   Building SmartBilling Offline Software-Only Updater EXE
echo =====================================================================
python build_updater.py
if %ERRORLEVEL% NEQ 0 (
    echo [ERROR] Build failed! Ensure Python and PyInstaller are installed.
    pause
    exit /b 1
)
echo [DONE] SmartBillingUpdater.exe created in project root.
pause
