@echo off
title SmartBillingPOS
cd /d "%~dp0"

echo ===================================================================
echo                     SMARTBILLING POS SYSTEM
echo ===================================================================
echo [*] Checking system environment...

:: Unblock any files in directory
powershell -NoProfile -Command "Get-ChildItem -Path '%~dp0' -Include *.exe,*.bat,*.py,*.vbs -Recurse -ErrorAction SilentlyContinue | Unblock-File -ErrorAction SilentlyContinue" >nul 2>&1

:: Prefer direct pythonw path (signed by Microsoft/Python Software Foundation, no console window)
set "PYTHONW_EXE=C:\Users\netco\AppData\Local\Programs\Python\Python315\pythonw.exe"
if exist "%PYTHONW_EXE%" (
    echo [+] Starting SmartBillingPOS in windowed mode...
    cd "%~dp0windows_app"
    start "" "%PYTHONW_EXE%" app.py
    exit
)

where pythonw >nul 2>&1
if %ERRORLEVEL% equ 0 (
    echo [+] Starting SmartBillingPOS in windowed mode...
    cd "%~dp0windows_app"
    start "" pythonw app.py
    exit
)

:: Fallback to python
where python >nul 2>&1
if %ERRORLEVEL% equ 0 (
    echo [+] Starting SmartBillingPOS with Python runtime...
    cd "%~dp0windows_app"
    python app.py
    exit
)

:: If Python is not found, launch SmartBillingPOS.exe
if exist "%~dp0SmartBillingPOS.exe" (
    echo [*] Launching standalone SmartBillingPOS.exe...
    start "" "%~dp0SmartBillingPOS.exe"
    exit
)

echo [!] Error: Python runtime not found.
pause
