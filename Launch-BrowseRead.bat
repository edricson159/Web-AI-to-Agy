@echo off
cd /d "%~dp0"
start "" pythonw "%~dp0bridge_server.py"
if errorlevel 1 (
    python "%~dp0bridge_server.py"
)
