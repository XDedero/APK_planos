from pathlib import Path
import shutil,subprocess,sys
ROOT=Path(__file__).resolve().parents[1]
work=ROOT/'.tools/mobile-cloud'
destination=work/'supabase'
shutil.copytree(ROOT/'supabase-api',destination,dirs_exist_ok=True)
command=[str(ROOT/'.tools/supabase/supabase.exe'),'functions','deploy','mobile-api',
         '--remote=xhfcldlrbcuvjngznsbg','--use-api','--no-verify-jwt','--workdir',str(work),
         '--agent','no','--output-format','text','--yes']
sys.exit(subprocess.run(command).returncode)
