"""Apply additive mobile-control migrations using the owner's existing private connection."""
from pathlib import Path
import sys,hashlib
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT.parent/'PanelEmpresas'))
from private_config import load
import psycopg
config=load()
if not config:
    raise SystemExit('Falta configurar la conexion privada en el panel del dueno.')
with psycopg.connect(config['uri'],sslmode='require',connect_timeout=15,autocommit=True,prepare_threshold=None) as db:
    before=db.execute('SELECT count(*) FROM app_runtime."mobileApp_company"').fetchone()[0]
    for path in sorted((ROOT/'supabase-api/migrations').glob('*.sql')):
        db.execute(path.read_text(encoding='utf-8'))
        print('Migracion aditiva aplicada:',path.name)
    assert db.execute('SELECT count(*) FROM app_runtime."mobileApp_company"').fetchone()[0]==before
    print('Empresas existentes conservadas. La publicacion queda protegida hasta validar la coordinacion PWA.')
