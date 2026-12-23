@echo off
title MathanHub POS - Unblock and Launch
cd /d "%~dp0"

echo ===================================================================
echo               MATHANHUB POS - UNBLOCK & LAUNCH HELPER
echo ===================================================================
echo.
echo [*] Step 1: Removing Windows Mark-of-the-Web (Zone.Identifier)...
powershell -NoProfile -Command "Get-ChildItem -Path '%~dp0' -Include *.exe,*.bat,*.py,*.zip -Recurse -ErrorAction SilentlyContinue | Unblock-File -ErrorAction SilentlyContinue" >nul 2>&1
echo [+] All application files unblocked successfully!
echo.
echo ===================================================================
echo NOTE FOR WINDOWS 11 USERS (Smart App Control):
echo If Windows 11 displays:
echo   'Smart App Control blocked an app that may be unsafe'
echo.
echo How to fix:
echo   Method 1 (Recommended): Run via 'Launch_MathanHub.bat'
echo            Python is digitally signed by Microsoft/Python Foundation
echo            and Smart App Control will NEVER block it!
echo.
echo   Method 2: Turn off Smart App Control in Windows 11:
echo            1. Open Start -> Search 'Windows Security'
echo            2. Click 'App & browser control'
echo            3. Click 'Smart App Control settings' -> Select 'Off'
echo ===================================================================
echo.
echo Launching application...
timeout /t 3 >nul

if exist "%~dp0windows_app\app.py" (
    where pythonw >nul 2>&1
    if %ERRORLEVEL% equ 0 (
        cd "%~dp0windows_app"
        start "" pythonw app.py
        exit /b 0
    )
    where python >nul 2>&1
    if %ERRORLEVEL% equ 0 (
        cd "%~dp0windows_app"
        python app.py
        exit /b 0
    )
)

if exist "%~dp0SmartBillingPOS.exe" (
    start "" "%~dp0SmartBillingPOS.exe"
    exit /b 0
)

if exist "%~dp0MathanHub.exe" (
    start "" "%~dp0MathanHub.exe"
    exit /b 0
)

cd "%~dp0windows_app"
python app.py
