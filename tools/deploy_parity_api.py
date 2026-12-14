"""Deploy the additive mobile API alongside the older APK's API."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
local_cli = ROOT / '.tools/supabase/supabase.exe'
cli = str(local_cli) if local_cli.is_file() else (shutil.which('supabase.cmd') or shutil.which('supabase'))
if not cli:
    raise FileNotFoundError('Supabase CLI not found in .tools/supabase or PATH.')
target = '--remote=xhfcldlrbcuvjngznsbg'
slug = 'mobile-api-v2'
pending_reports = ROOT / 'supabase-api/migrations/20261127010000_android_reports.sql'


def report_requests_exists(work):
    result = subprocess.run(
        [str(cli), 'db', 'query', target, '--read-only', '--output', 'json',
         "SELECT to_regclass('app_mobile.report_requests') AS table_name;",
         '--workdir', str(work), '--agent', 'no'],
        capture_output=True, text=True, encoding='utf-8', check=True,
    )
    start = min((pos for ch in ('{', '[') if (pos := result.stdout.find(ch)) >= 0), default=-1)
    if start < 0:
        return False
    payload = json.loads(result.stdout[start:])
    rows = payload.get('rows', []) if isinstance(payload, dict) else payload
    return bool(rows and rows[0].get('table_name'))


with tempfile.TemporaryDirectory(prefix='planos-api-v2-') as directory:
    work = Path(directory)
    functions = work / 'supabase/functions'
    shutil.copytree(ROOT / 'supabase-api/functions/mobile-api', functions / slug)
    (work / 'supabase/config.toml').write_text(
        f'project_id = "planos-android-local"\n[functions.{slug}]\nverify_jwt = false\n', encoding='utf-8',
    )
    if not report_requests_exists(work):
        subprocess.run([str(cli), 'db', 'query', target, '--file', str(pending_reports), '--yes',
                        '--workdir', str(work), '--agent', 'no'], check=True)
    subprocess.run([str(cli), 'functions', 'deploy', slug, target, '--use-api', '--no-verify-jwt',
                    '--workdir', str(work), '--agent', 'no', '--yes'], check=True)
