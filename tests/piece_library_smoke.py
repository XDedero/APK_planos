"""Exercise the Android piece library with an isolated account and SQLite database."""
import base64
import json
import sys
import tempfile
import time
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from openpyxl import Workbook

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))
from android_runtime import engine
from android_runtime.cloud import CloudError


def call(url, body=None, *, multipart=None, status=200):
    request = {'url': url, 'method': 'POST' if body is not None or multipart else 'GET'}
    if body is not None:
        request.update(body=json.dumps(body), headers={'Content-Type': 'application/json'})
    if multipart:
        request['multipart'] = multipart
    response = json.loads(engine.dispatch(json.dumps(request)))
    assert response['status'] == status, (url, response)
    return json.loads(response['text']) if 'application/json' in response['headers'].get('Content-Type', '') else response


def save_piece(workbook, category_id, name, sheet, *, status=201):
    return call('/api/piece-library/register/', {
        'workbook_id': workbook['id'], 'revision': workbook['revision'],
        'sheet': sheet, 'category_id': category_id, 'name': name,
    }, status=status)


identity = {
    'principal_id': 'piece-test', 'company_id': str(uuid4()), 'username': 'piece_owner',
    'rut': '12345678-5', 'first_name': 'Prueba', 'last_name': 'Local',
    'company_name': 'Empresa ficticia', 'role': 'administrator', 'primary_administrator': True,
}
session = {'user': identity, 'access_token': 'local-test', 'offline_until': time.time() + 86400}
category = {'id': str(uuid4()), 'name': 'Piezas de prueba', 'maintenance_required': False}
path = '/api/piece-library/'

with tempfile.TemporaryDirectory(prefix='planos-pieces-', ignore_cleanup_errors=True) as directory:
    engine.initialize(directory, json.dumps({'apiBase': 'https://test.supabase.co/functions/v1/mobile-api'}))
    from android_runtime.models import PendingOperation
    from django.db import connections
    from mobileApp.models import SavedPiece
    from mobileApp.xlsx_package import sheet_names

    try:
        with patch('android_runtime.engine.secret_store'), patch('android_runtime.cloud.request', return_value=session):
            call('/')
            call('/api/auth/login/', {'username': identity['rut'], 'password': 'test-password'})
        with patch('android_runtime.cloud.request', return_value=category):
            created = call('/api/administration/categories/', category | {'id': None})

        with patch('android_runtime.cloud.request', side_effect=CloudError('Sin conexión')):
            draft = call(path + 'import/', {'blank': True, 'category_id': created['id']}, status=201)['workbook']
            sheet = draft['sheets'][0]['name']
            draft = call(draft['save_url'], {
                'revision': draft['revision'], 'sheet': sheet, 'context': 'piece-import',
                'edits': [{'sheet': sheet, 'row': 20, 'col': 2, 'value': 'Dato conservado'}],
            })
            saved = save_piece(draft, created['id'], 'Pieza desde plantilla', sheet)
            piece = saved['piece']
            assert save_piece(saved['workbook'], created['id'], 'Duplicado', sheet, status=409)['existing']['id'] == piece['id']
            assert call(path)['pieces'][0]['id'] == piece['id']
            assert call(path + '?q=PLANTILLA')['total'] == 1
            assert call(path + '?q=importada')['total'] == 0

            book = Workbook()
            book.active.title = 'Descartar'
            book.create_sheet('Conservar')['A1'] = 'Pieza importada'
            stream = BytesIO()
            book.save(stream)
            token = uuid4().hex
            engine.upload_chunk(token, base64.b64encode(stream.getvalue()).decode())
            imported = call(path + 'import/', multipart=[
                {'name': 'file', 'file': token, 'filename': 'varias-hojas.xlsx'},
                {'name': 'category_id', 'value': created['id']},
            ], status=201)['workbook']
            second = save_piece(imported, created['id'], 'Pieza importada', 'Conservar')['piece']
            assert sheet_names(SavedPiece.objects.get(pk=second['id']).workbook.content) == ['Conservar']

            engine.activate(session)
            call('/')
            assert {record['id'] for record in call(path)['pieces']} == {piece['id'], second['id']}
            edit = call(piece['edit_url'], {})['workbook']
            updated = call(piece['update_url'], {
                'piece_revision': piece['workbook']['revision'], 'workbook_id': edit['id'],
                'revision': edit['revision'], 'sheet': sheet, 'name': 'Pieza modificada',
                'category_id': created['id'],
            })['piece']
            assert updated['workbook']['revision'] == piece['workbook']['revision'] + 1
            assert call(path + '?q=modificada')['total'] == 1
            call(second['delete_url'], {'revision': second['workbook']['revision']})
            assert call(path)['total'] == 1
            # Earlier versions could leave a catalog operation blocking sign-out.
            PendingOperation.objects.create(kind='catalog', entity='piece-catalog', payload={}, state='conflict')
            assert call('/api/native/state/')['count'] == 0
            with patch('android_runtime.engine.secret_store'):
                call('/api/auth/logout/', {})
            engine.activate(session)
            assert call(path)['pieces'][0]['name'] == 'Pieza modificada'
    finally:
        connections.close_all()

print('PASS: new category, offline create/import, selected sheet, list/search, restart, edit, delete, logout.')
