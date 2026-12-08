@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\pythonw.exe" (
    echo [ERROR] Virtual environment not found.
    echo Create it with:
    echo   py -3.12 -m venv .venv
    echo   .venv\Scripts\python -m pip install -r requirements.txt
    echo.
    pause
    exit /b 1
)

if not exist ".temp" mkdir ".temp"

start "" /D "%~dp0" ".venv\Scripts\pythonw.exe" main.py

echo Modbus Scan Tools started.
exit /b 0
