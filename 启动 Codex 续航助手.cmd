@echo off
setlocal
cd /d "%~dp0"

where pyw >nul 2>nul
if not errorlevel 1 (
    start "" pyw -3 "%~dp0codex_continue.pyw"
    exit /b 0
)

where pythonw >nul 2>nul
if errorlevel 1 (
    echo Python 3 was not found. Install Python 3 with Tkinter, then run this file again.
    pause
    exit /b 1
)

start "" pythonw "%~dp0codex_continue.pyw"
exit /b 0

