@echo off
title MathanHub POS Terminal
cd /d "%~dp0"

echo ===================================================================
echo                     MATHANHUB POS SYSTEM
echo ===================================================================
echo [*] Checking system environment and unlocking components...

:: Remove Windows Mark-of-the-Web (Zone.Identifier) if present
powershell -NoProfile -Command "Get-ChildItem -Path '%~dp0' -Include *.exe,*.bat,*.py,*.vbs -Recurse -ErrorAction SilentlyContinue | Unblock-File -ErrorAction SilentlyContinue" >nul 2>&1

:: Prefer direct pythonw path (signed by Microsoft/Python Software Foundation, no console window)
set "PYTHONW_EXE=C:\Users\netco\AppData\Local\Programs\Python\Python315\pythonw.exe"
if exist "%PYTHONW_EXE%" (
    echo [+] Starting MathanHub in windowed mode...
    cd "%~dp0windows_app"
    start "" "%PYTHONW_EXE%" app.py
    exit
)

where pythonw >nul 2>&1
if %ERRORLEVEL% equ 0 (
    echo [+] Starting MathanHub in windowed mode...
    cd "%~dp0windows_app"
    start "" pythonw app.py
    exit
)

:: Check if Python is available in PATH
where python >nul 2>&1
if %ERRORLEVEL% equ 0 (
    echo [+] Python runtime detected.
    echo [*] Starting MathanHub Desktop Application...
    echo [*] Server: http://127.0.0.1:8765
    echo ===================================================================
    cd "%~dp0windows_app"
    python app.py
    exit
)

:: If Python is not in PATH, try launching standalone EXEs
if exist "%~dp0SmartBillingPOS.exe" (
    echo [*] Launching standalone SmartBillingPOS.exe...
    start "" "%~dp0SmartBillingPOS.exe"
    exit
)

if exist "%~dp0MathanHub.exe" (
    echo [*] Launching standalone MathanHub.exe...
    start "" "%~dp0MathanHub.exe"
    exit
)

echo [!] Error: Neither Python nor executable could be launched.
echo Please install Python 3.10+ or check application files.
pause
