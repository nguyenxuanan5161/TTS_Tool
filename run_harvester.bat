@echo off
chcp 65001 >nul
cd /d "%~dp0"
python -c "import playwright" 2>nul
if errorlevel 1 (
    echo [!] Chua cai playwright. Dang cai dat tu requirements-harvester.txt...
    pip install -r requirements-harvester.txt
)
python run_harvester.py
pause
