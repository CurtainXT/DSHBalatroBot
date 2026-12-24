@echo off
setlocal
cd /d "%~dp0"
set "SCRIPT=%~dp0thought_overlay.py"

if exist "%~dp0.venv\Scripts\pythonw.exe" (
    start "" "%~dp0.venv\Scripts\pythonw.exe" "%SCRIPT%" %*
    exit /b 0
)

where python.exe >nul 2>nul
if errorlevel 1 (
    echo [start_overlay] Python not found. Create .venv or install Python. 1>&2
    exit /b 1
)
start "" python.exe "%SCRIPT%" %*
