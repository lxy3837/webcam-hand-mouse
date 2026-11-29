@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo [i] venv not found, creating with Python 3.11 ...
    py -3.11 -m venv .venv || goto :err
    ".venv\Scripts\python.exe" -m pip install --upgrade pip
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
)
".venv\Scripts\python.exe" hand_mouse.py
echo.
echo [exited] press any key to close.
pause >nul
goto :eof
:err
echo [!] setup failed.
pause
