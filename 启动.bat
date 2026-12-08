@echo off
rem =====================================================================
rem  Modbus TCP 批量读取工具 - 启动脚本
rem  [FIX-12] 原脚本硬编码了某个机器上的 Python 绝对路径，换机器就起不来。
rem           现在按 py 启动器 -> python 的顺序自动查找。
rem =====================================================================
setlocal
cd /d "%~dp0"

set "RUNNER="
where py >nul 2>nul
if not errorlevel 1 set "RUNNER=py -3"

if not defined RUNNER (
    where python >nul 2>nul
    if not errorlevel 1 set "RUNNER=python"
)

if not defined RUNNER (
    echo [ERROR] 未找到 Python。请安装 Python 3.8 或更高版本，
    echo         安装时勾选 "Add python.exe to PATH"。
    echo.
    pause
    exit /b 1
)

rem [FIX-13] 依赖检查：只提示，不自动执行 pip（避免未经授权联网装包）
%RUNNER% -c "import pymodbus" >nul 2>nul
if errorlevel 1 (
    echo [WARN] 未检测到 pymodbus，程序可能无法正常读取。
    echo        请先执行:  %RUNNER% -m pip install -r requirements.txt
    echo.
)

if not exist ".temp" mkdir ".temp"

rem [FIX-25] 程序自身的运行日志在 .temp\modbus-scan.log，这里只收集崩溃时的 stderr
%RUNNER% "main.py" 2>".temp\run_err.log"
if errorlevel 1 (
    echo.
    echo [Program exited with error. Details:]
    type ".temp\run_err.log"
    echo.
    pause
)
endlocal
