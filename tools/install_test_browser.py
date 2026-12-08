from pathlib import Path
import os,subprocess
ROOT=Path(__file__).resolve().parents[1]
environment=os.environ.copy();environment['PLAYWRIGHT_BROWSERS_PATH']=str(ROOT/'.tools/playwright')
python=ROOT.parent/'proyectomobile/.venv-local/Scripts/python.exe'
subprocess.run([str(python),'-m','playwright','install','chromium','--only-shell'],env=environment,check=True)
