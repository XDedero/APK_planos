"""Deploy the additive mobile API alongside the older APK's API."""
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
cli = ROOT / '.tools/supabase/supabase.exe'
target = '--remote=xhfcldlrbcuvjngznsbg'
slug = 'mobile-api-v2'
pending_reports = ROOT / 'supabase-api/migrations/20261127010000_android_reports.sql'

with tempfile.TemporaryDirectory(prefix='planos-api-v2-') as directory:
    work = Path(directory)
    functions = work / 'supabase/functions'
    shutil.copytree(ROOT / 'supabase-api/functions/mobile-api', functions / slug)
    (work / 'supabase/config.toml').write_text(
        f'project_id = "planos-android-local"\n[functions.{slug}]\nverify_jwt = false\n', encoding='utf-8',
    )
    subprocess.run([str(cli), 'db', 'query', target, '--file', str(pending_reports), '--yes',
                    '--workdir', str(work), '--agent', 'no'], check=True)
    subprocess.run([str(cli), 'functions', 'deploy', slug, target, '--use-api', '--no-verify-jwt',
                    '--workdir', str(work), '--agent', 'no', '--yes'], check=True)
