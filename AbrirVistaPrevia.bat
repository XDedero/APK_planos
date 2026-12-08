@echo off
setlocal
cd /d "%~dp0"
"..\proyectomobile\.venv-local\Scripts\python.exe" -X utf8 tools\preview.py
pause
