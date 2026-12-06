@echo off
rem Starts the bridge, creating its Python environment on first run.
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo First run: creating Python environment...
    py -3 -m venv .venv || python -m venv .venv || (echo Python 3.11+ is required. & pause & exit /b 1)
    ".venv\Scripts\python.exe" -m pip install -q -r requirements.txt || (pause & exit /b 1)
)
".venv\Scripts\python.exe" -m xpbridge %*
if errorlevel 1 pause
