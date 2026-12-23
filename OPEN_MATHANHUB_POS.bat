@echo off
title MathanHub POS
cd /d "%~dp0"

echo ===================================================================
echo                     MATHANHUB POS SYSTEM
echo ===================================================================
echo [*] Launching application...

:: Direct pythonw (digitally signed by Microsoft/Python Software Foundation)
set "PYTHONW_EXE=C:\Users\netco\AppData\Local\Programs\Python\Python315\pythonw.exe"
if exist "%PYTHONW_EXE%" (
    cd "%~dp0windows_app"
    start "" "%PYTHONW_EXE%" app.py
    exit
)

where pythonw >nul 2>&1
if %ERRORLEVEL% equ 0 (
    cd "%~dp0windows_app"
    start "" pythonw app.py
    exit
)

where python >nul 2>&1
if %ERRORLEVEL% equ 0 (
    cd "%~dp0windows_app"
    python app.py
    exit
)

echo [!] Error: Python runtime not found.
pause
