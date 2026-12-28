@echo off
cd /d "%~dp0"
start "" /b powershell -NoProfile -Command "Start-Sleep 3; Start-Process http://127.0.0.1:8765"
.venv\Scripts\python.exe -m recordweb serve
pause
