@echo off
setlocal
cd /d "%~dp0"
python tools\setup_toolchain.py
if errorlevel 1 goto failed
python tools\prepare_package.py
if errorlevel 1 goto failed
python tools\build_apk.py
if errorlevel 1 goto failed
echo APK disponible en la carpeta dist.
pause
exit /b 0
:failed
echo No se completo la compilacion. Revise el mensaje anterior.
pause
exit /b 1
