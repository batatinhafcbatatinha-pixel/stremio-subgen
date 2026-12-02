@echo off
rem Starts the local AI subtitle service (http://<this PC>:7861) and Ollama.
cd /d "%~dp0"
start "" /b "%LOCALAPPDATA%\Programs\Ollama\ollama.exe" serve >nul 2>&1
.venv\Scripts\python -m subgen
