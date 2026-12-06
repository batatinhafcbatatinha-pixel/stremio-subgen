@echo off
rem Starts the service in the background with an icon by the clock (no window).
cd /d "%~dp0"
start "" /b "%LOCALAPPDATA%\Programs\Ollama\ollama.exe" serve >nul 2>&1
start "" .venv\Scripts\pythonw -m subgen.tray
