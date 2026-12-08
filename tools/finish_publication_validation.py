"""Clean only generated test fixtures, then report the user's durable outbox."""
from pathlib import Path
import json,re,sys
from uuid import uuid4
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT/'python'))
from android_runtime import engine
from android_runtime.cloud import SessionClient
config=json.loads((ROOT/'web/app-config.json').read_text());config['automaticSync']=False
engine.initialize(str(ROOT/'.private/preview'),json.dumps(config))
if not engine.principal:raise SystemExit('No hay sesión normal guardada.')
client=SessionClient(engine.principal);fresh=client.request('/auth/session');client.renew({**client.session,**fresh})
for item in client.request('/projects')['projects']:
    if re.fullmatch(r'Validacion temporal Codex [a-f0-9]{12}\.pdf',item['name']):
        current=client.request('/projects/'+item['id'])
        assert current['owner_username']==client.session['user']['username']
        result=client.request('/projects/'+item['id'],{'operation_id':str(uuid4()),'base_revision':current['revision']},method='DELETE')
        assert result['deleted'];print('Retirado únicamente el proyecto temporal de validación:',item['name'])
from android_runtime.models import PendingOperation
print('Guardados reales pendientes:',json.dumps(list(PendingOperation.objects.exclude(state='done').values('entity','kind','state','error')),ensure_ascii=False))
from django.db import connections
connections.close_all()
