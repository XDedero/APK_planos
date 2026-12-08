"""Build, inspect and verify the signed arm64 APK before copying it to dist."""
import argparse
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import struct
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))
from android_runtime.desktop_crypto import protect

PRIVATE_NAMES = ('gdrive-token', 'client_secret_', 'conexion-base-datos', 'owner-signing',
                 'owner-release', '.sqlite3', '.dpapi')
RENDER_HOST = re.compile(rb'onrender\.com|render\.com|RENDER_EXTERNAL|proyectomobile-1', re.I)


def inspect_entry(name, content):
    if any(value in name.lower() for value in PRIVATE_NAMES):
        raise RuntimeError(f'Private artifact in APK: {name}')
    if RENDER_HOST.search(content):
        raise RuntimeError(f'Render reference in APK: {name}')


def aligned_elf(content):
    if content[:6] != b'\x7fELF\x02\x01':
        return False
    phoff = struct.unpack_from('<Q', content, 32)[0]
    phsize, phcount = struct.unpack_from('<HH', content, 54)
    if phsize < 56 or phoff + phsize * phcount > len(content):
        return False
    loads = []
    for number in range(phcount):
        start = phoff + number * phsize
        kind, _, offset, address, _, _, _, alignment = struct.unpack_from('<II6Q', content, start)
        if kind == 1:
            loads.append(alignment >= 16384 and (address - offset) % 16384 == 0)
    return bool(loads) and all(loads)


def inspect_apk(apk):
    native = []
    misaligned = []
    with ZipFile(apk) as package:
        config = json.loads(package.read('assets/app-config.json'))
        current = json.loads((ROOT / 'web/app-config.json').read_text())
        destination = urlsplit(config['apiBase'])
        if config != current or destination.scheme != 'https' or not destination.hostname.endswith('.supabase.co'):
            raise RuntimeError('Unexpected cloud configuration in APK')
        for item in package.infolist():
            if item.is_dir():
                continue
            name = item.filename
            content = package.read(item)
            if name.startswith('assets/chaquopy/') and name.endswith('.imy'):
                with ZipFile(io.BytesIO(content)) as archive:
                    for member in archive.infolist():
                        if member.is_dir():
                            continue
                        data = archive.read(member)
                        label = name + ':' + member.filename
                        inspect_entry(label, data)
                        if member.filename.endswith('.so'):
                            native.append(label)
                            if not aligned_elf(data):
                                misaligned.append(label)
            else:
                inspect_entry(name, content)
            if name.startswith('lib/') and name.endswith('.so'):
                native.append(name)
                if not aligned_elf(content):
                    misaligned.append(name)
    return config, destination.hostname, len(native), misaligned


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--separate-signature', action='store_true',
                        help='Use a separate release key when the original signing key is unavailable.')
    parser.add_argument('--signing-dir', type=Path, help='Use a dedicated directory for the signing key and password.')
    args = parser.parse_args()
    directory = ROOT / '.signing'
    if args.separate_signature:
        directory /= 'separate'
    directory = args.signing_dir.resolve() if args.signing_dir else directory
    directory.mkdir(parents=True, exist_ok=True)
    protected = directory / 'owner-signing.dpapi'
    signing_file = directory / 'owner-release.p12'
    if protected.exists() != signing_file.exists():
        raise RuntimeError('The release signing key or its protected password is missing.')
    if not protected.exists():
        protected.write_bytes(protect(json.dumps({'password': secrets.token_urlsafe(40)}).encode()))
    password = json.loads(protect(protected.read_bytes(), decrypt=True))['password']
    environment = os.environ.copy()
    environment.update(PLANOS_SIGNING_PASSWORD=password, PLANOS_SIGNING_FILE=str(signing_file))
    if not signing_file.exists():
        subprocess.run([str(Path(environment['JAVA_HOME']) / 'bin/keytool.exe'), '-genkeypair',
                        '-keystore', str(signing_file), '-storetype', 'PKCS12',
                        '-storepass:env', 'PLANOS_SIGNING_PASSWORD', '-keypass:env', 'PLANOS_SIGNING_PASSWORD',
                        '-alias', 'planos', '-keyalg', 'RSA', '-keysize', '3072', '-validity', '10000',
                        '-dname', 'CN=Planos Local, O=Planos, C=CL'], env=environment, check=True)
    subprocess.run([str(ROOT / 'android/gradlew.bat'), '--no-daemon', ':app:lintRelease', ':app:assembleRelease'],
                   cwd=ROOT / 'android', env=environment, check=True)
    del environment['PLANOS_SIGNING_PASSWORD']
    del environment['PLANOS_SIGNING_FILE']
    outputs = ROOT / 'android/app/build/outputs/apk/release'
    [build] = json.loads((outputs / 'output-metadata.json').read_text())['elements']
    source = outputs / build['outputFile']
    sdk = Path(environment['ANDROID_HOME']) / 'build-tools/36.0.0'
    signer = str(sdk / 'apksigner.bat')
    verification = subprocess.run([signer, 'verify', '--verbose', '--print-certs', str(source)],
                                  capture_output=True, text=True, env=environment, check=True)
    alignment = subprocess.run([str(sdk / 'zipalign.exe'), '-c', '-P', '16', '4', str(source)],
                               capture_output=True, text=True, check=True)
    config, host, native_count, misaligned = inspect_apk(source)
    dist = ROOT / 'dist'
    dist.mkdir(exist_ok=True)
    apk = dist / f"PlanosLocal-{build['versionName']}-arm64.apk"
    previous_versions = [(tuple(map(int, version.split('.'))), path)
                         for path in dist.glob('PlanosLocal-*-arm64.apk')
                         if (match := re.fullmatch(r'PlanosLocal-(\d+(?:\.\d+)*)-arm64\.apk', path.name))
                         and (version := match[1])]
    current_version = tuple(map(int, build['versionName'].split('.')))
    previous = max((item for item in previous_versions if item[0] < current_version), default=((), None))[1]
    signing_digest = re.compile(r'certificate SHA-256 digest: (\w+)')
    [certificate] = signing_digest.findall(verification.stdout)
    matches_previous = False
    if previous is not None:
        old = subprocess.run([signer, 'verify', '--print-certs', str(previous)],
                             capture_output=True, text=True, env=environment, check=True)
        matches_previous = signing_digest.findall(old.stdout) == [certificate]
        if not matches_previous and not args.separate_signature:
            raise RuntimeError('The certificate differs from the previous version.')
    shutil.copy2(source, apk)
    (dist / 'signature-verification.txt').write_text(verification.stdout, encoding='utf-8')
    with apk.open('rb') as stream:
        sha256 = hashlib.file_digest(stream, 'sha256').hexdigest()
    report = {
        'file': apk.name, 'version_code': build['versionCode'],
        'bytes': apk.stat().st_size, 'MiB': round(apk.stat().st_size / 1048576, 2), 'sha256': sha256,
        'signature_verified': True, 'matches_previous_certificate': matches_previous,
        'zip_alignment_16k': alignment.returncode == 0, 'native_libraries_checked': native_count,
        'native_libraries_without_16k_alignment': misaligned,
        'min_android': 8, 'abi': 'arm64-v8a', 'api_protocol': config['protocol'],
        'api_host': host, 'render_references_found': 0,
    }
    (dist / 'build-report.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
