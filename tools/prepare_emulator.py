from pathlib import Path
import os,subprocess,shutil
sdk=Path(os.environ['ANDROID_HOME'])
if shutil.disk_usage(sdk).free < 6*1024**3:
    raise SystemExit('No hay espacio suficiente para preparar el emulador de pruebas.')
manager=sdk/'cmdline-tools/latest/bin/sdkmanager.bat'
subprocess.run([str(manager),'emulator','system-images;android-35;default;x86_64'],check=True)
subprocess.run([str(sdk/'emulator/emulator.exe'),'-accel-check'],check=False)
