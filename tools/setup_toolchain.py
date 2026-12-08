"""Prepare reproducible build dependencies without Android Studio."""
from pathlib import Path
import os, json, urllib.request, zipfile, hashlib, subprocess, sys
ROOT = Path(__file__).resolve().parents[1]
def fetch(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent':'Mozilla/5.0'}), timeout=120) as response:
        return response.read()
tools = ROOT / '.tools'
tools.mkdir(exist_ok=True)
python = tools / 'python/tools/python.exe'
if not python.is_file():
    versions = json.loads(fetch('https://api.nuget.org/v3-flatcontainer/python/index.json'))['versions']
    version = [v for v in versions if v.startswith('3.13.') and '-' not in v][-1]
    package = fetch(f'https://api.nuget.org/v3-flatcontainer/python/{version}/python.{version}.nupkg')
    archive = tools / 'python.nupkg'
    archive.write_bytes(package)
    with zipfile.ZipFile(archive) as z:
        for info in z.infolist():
            dest = (tools / 'python' / info.filename).resolve()
            if not dest.is_relative_to((tools / 'python').resolve()):
                raise ValueError('Unsafe archive path')
        z.extractall(tools / 'python')
    print('Python de compilacion:', version, flush=True)
sdk = Path(os.environ.get('ANDROID_HOME') or Path(os.environ['LOCALAPPDATA']) / 'Android/Sdk')
sdk_property = sdk.as_posix().replace(':', r'\:')
python_property = python.as_posix().replace(':', r'\:')
properties = f'sdk.dir={sdk_property}\nbuildPython={python_property}\n'
(ROOT / 'android/local.properties').write_text(properties, encoding='utf-8')
wrapper = ROOT / 'android/gradle/wrapper'
wrapper.mkdir(parents=True, exist_ok=True)
for filename, relative in [('gradle-wrapper.jar','gradle/wrapper/gradle-wrapper.jar'), ('gradlew.bat','gradlew.bat')]:
    destination = wrapper / filename if filename.endswith('.jar') else ROOT / 'android' / filename
    if not destination.exists():
        destination.write_bytes(fetch('https://raw.githubusercontent.com/gradle/gradle/v8.13.0/' + relative))
checksum = fetch('https://services.gradle.org/distributions/gradle-8.13-bin.zip.sha256').decode().strip()
(wrapper / 'gradle-wrapper.properties').write_text('distributionBase=GRADLE_USER_HOME\ndistributionPath=wrapper/dists\ndistributionUrl=https\\://services.gradle.org/distributions/gradle-8.13-bin.zip\ndistributionSha256Sum=' + checksum + '\nzipStoreBase=GRADLE_USER_HOME\nzipStorePath=wrapper/dists\n', encoding='utf-8')
print('Herramientas fijadas: Gradle 8.13, AGP 8.13.2, Python 3.13, Chaquopy 17.2.', flush=True)
