@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\pyinstaller.exe" (
    echo [ERROR] PyInstaller not found in virtual environment.
    echo Install it with:
    echo   .venv\Scripts\python -m pip install pyinstaller
    echo.
    pause
    exit /b 1
)

".venv\Scripts\pyinstaller.exe" --onefile --windowed --clean --noconfirm --name ModbusScanTools main.py

echo.
echo Build done: "%~dp0dist\ModbusScanTools.exe"
pause
exit /b 0
