@echo off
setlocal
cd /d "%~dp0"
start "Whisper Local - GPU Bridge" "%~dp0.venv\Scripts\pythonw.exe" -m whisper_key.main
