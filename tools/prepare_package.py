from pathlib import Path
import shutil
ROOT=Path(__file__).resolve().parents[1]
source=(ROOT/'python/mobileApp/static').resolve()
target=(ROOT/'source-snapshot/mobileApp-static').resolve()
assert source.is_relative_to(ROOT) and target.is_relative_to(ROOT)
if source.exists() and not target.exists():
    target.parent.mkdir(parents=True,exist_ok=True)
    source.rename(target)
print('Los recursos web se incluyen una sola vez en la APK.')
