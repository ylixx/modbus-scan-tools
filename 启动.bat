@echo off
cd /d "%~dp0"

set "PY=C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe"

if not exist "%PY%" (
    echo [ERROR] Python not found: %PY%
    pause
    exit /b 1
)

if not exist ".temp" mkdir ".temp"

"%PY%" "main.py" 2>".temp\run_err.log"
if %ERRORLEVEL% neq 0 (
    echo.
    echo [Program exited with error. Details:]
    type ".temp\run_err.log"
    echo.
    pause
)
