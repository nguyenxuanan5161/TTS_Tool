@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo ============================================================
echo   Khoi chay Vbee TTS Tool (Local Web Studio)
echo ============================================================

where python >nul 2>nul
if errorlevel 1 (
    echo [LOI] Khong tim thay Python trong PATH. Hay cai dat Python 3.10+ truoc.
    pause
    exit /b 1
)

if exist ".venv\Scripts\python.exe" (
    set "PY_EXE=.venv\Scripts\python.exe"
) else (
    set "PY_EXE=python"
)

"%PY_EXE%" -c "import flask, requests" >nul 2>nul
if errorlevel 1 (
    echo [+] Dang cai dat cac thu vien can thiet tu requirements.txt...
    "%PY_EXE%" -m pip install -r requirements.txt
)

"%PY_EXE%" run.py
pause
