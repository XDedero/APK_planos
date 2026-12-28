"""Verify manifest-only auto-save, conditional Excel upload, .planproj on export only, and 3-way rebase."""
import base64
import copy
import hashlib
import io
import json
import logging
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))
from android_runtime import engine, publication


def run():
    with tempfile.TemporaryDirectory(prefix='planos-manifest-autosave-', ignore_cleanup_errors=True) as temporary:
        try:
            engine.initialize(temporary, json.dumps({
                'apiBase': 'https://test.supabase.co/functions/v1/mobile-api',
                'automaticSync': False,
            }))
            identity = {
                'principal_id': 'manifest-admin',
                'company_id': str(uuid4()),
                'username': 'company_owner',
                'rut': '12345678-5',
                'first_name': 'Manifest',
                'last_name': 'Test',
                'role': 'administrator',
                'primary_administrator': True,
                'company_name': 'Empresa Test',
                'base_color': '#126e45',
            }
            session = {'user': identity, 'access_token': 'fake-token', 'offline_until': time.time() + 86400}
            engine.activate(session)
            engine.resource('/')

            from pypdf import PdfWriter
            from mobileApp import live_plans, project_service
            from mobileApp.models import PdfPlan, SavedProject
            from android_runtime.models import PendingOperation, RemoteReference

            def call(url, data=None):
                res = json.loads(engine.dispatch(json.dumps({
                    'url': url,
                    'method': 'POST' if data is not None else 'GET',
                    'headers': {'Content-Type': 'application/json'},
                    'body': json.dumps(data) if data is not None else '',
                })))
                assert res['status'] < 300, (url, res)
                return json.loads(res['text']) if 'application/json' in res['headers'].get('Content-Type', '') else res

            stream = io.BytesIO()
            writer = PdfWriter()
            writer.add_blank_page(width=600, height=800)
            writer.write(stream)
            pdf_bytes = stream.getvalue()
            engine.upload_chunk('f' * 32, base64.b64encode(pdf_bytes).decode())
            imported = json.loads(engine.dispatch(json.dumps({
                'url': '/api/pdf/plans/import/',
                'method': 'POST',
                'multipart': [{'name': 'file', 'file': 'f' * 32, 'filename': 'FastPlan.pdf', 'type': 'application/pdf'}],
            })))
            assert imported['status'] == 201, imported
            plan = json.loads(imported['text'])
            plan = plan.get('plan', plan)

            # 1. Live edits must NOT call export_project and must leave SavedProject.content == ''
            export_calls = [0]
            real_export = project_service.export_project

            def spy_export(*args, **kwargs):
                export_calls[0] += 1
                return real_export(*args, **kwargs)

            with patch('mobileApp.project_service.export_project', side_effect=spy_export), \
                 patch('mobileApp.project_views.export_project', side_effect=spy_export):
                call(plan['markers_url'], {'page': 1, 'x': 0.25, 'y': 0.35, 'label': 'Motor M1'})
                sector_id = str(uuid4())
                sector = {
                    'id': sector_id, 'name': 'Sector A', 'shape': 'rectangle', 'color': '#22c55e',
                    'page': 1, 'x': 300, 'y': 300, 'width': 120, 'height': 90, 'rotation': 0,
                }
                call(plan['sectors_url'], {'action': 'save', 'sector': sector, 'previous': None})
                call(plan['save_project_url'], {})
            assert export_calls[0] == 0, f'Live edits must not call export_project, called {export_calls[0]} times'
            saved = SavedProject.objects.get(pdf_plan_id=plan['id'])
            assert saved.__dict__['content'] == '', saved.__dict__['content']
            op = PendingOperation.objects.get(kind='project', state='pending')
            assert op.payload.get('snapshot_format') == 'manifest_v1', op.payload
            assert op.payload.get('manifest_ref') and op.payload.get('workbook_ref')

            # Confirm plan_sectors is in IMMEDIATE_BACKUP_VIEWS
            assert 'plan_sectors' in live_plans.IMMEDIATE_BACKUP_VIEWS

            # 2. Initial upload sends workbook in 1 single PUT (<=4MiB) and validates against PWA cloud-workbook.js
            state = {'calls': [], 'begins': {}, 'transfers': {}, 'receipts': {}, 'require_stub_once': False, 'latest_rev': '', 'latest_meta_rev': 'meta-1', 'latest_wb': b'', 'latest_manifest': None}

            class FakeClient:
                def __init__(self, sess):
                    self.session = copy.deepcopy(sess)

                def request(self, path, data=None, **kwargs):
                    method = kwargs.get('method', 'POST' if data is not None else 'GET')
                    state['calls'].append((method, path, copy.deepcopy(data) if isinstance(data, dict) else None))
                    if path == '/publications/begin':
                        op_id = data['operation_id']
                        state['begins'][op_id] = data
                        if data.get('metadata_only'):
                            if state['require_stub_once']:
                                state['require_stub_once'] = False
                                return {'require_workbook': True}
                            rev = hashlib.sha256(op_id.encode()).hexdigest()
                            meta_rev = 'meta-' + op_id[:8]
                            state['latest_rev'] = rev
                            state['latest_meta_rev'] = meta_rev
                            state['latest_manifest'] = copy.deepcopy(data['manifest'])
                            receipt = {
                                'id': 'cloud-pdf-1', 'source': 'cloud-pdf-1', 'workbook': 'cloud-wb-1',
                                'projectKey': data['project_key'], 'revision': rev, 'metadata_revision': meta_rev,
                                'name': data['name'], 'kind': 'pdf',
                                'files': {
                                    'source': {'id': 'cloud-pdf-1', 'size': str(data['files']['source']['size']), 'md5Checksum': data['files']['source']['md5'], 'sha256Checksum': data['files']['source']['sha256']},
                                    'workbook': {'id': 'cloud-wb-1', 'size': str(data['files']['workbook']['size']), 'md5Checksum': data['files']['workbook']['md5'], 'sha256Checksum': data['files']['workbook']['sha256']},
                                },
                            }
                            state['receipts'][op_id] = receipt
                            return {'committed': True, 'receipt': receipt}
                        return {'operation_id': op_id}
                    if '/upload/' in path:
                        op_id = path.split('/')[2]
                        role = path.rsplit('/', 1)[-1]
                        parts = state['transfers'].setdefault((op_id, role), bytearray())
                        if method == 'PUT':
                            parts.extend(kwargs['binary'])
                        return {'offset': len(parts)}
                    if path == '/publications/commit':
                        op_id = data['operation_id']
                        payload = state['begins'][op_id]
                        wb_bytes = bytes(state['transfers'][(op_id, 'workbook')])
                        src_bytes = bytes(state['transfers'].get((op_id, 'source'), pdf_bytes))
                        assert hashlib.md5(wb_bytes).hexdigest() == payload['files']['workbook']['md5']
                        assert hashlib.md5(src_bytes).hexdigest() == payload['files']['source']['md5']
                        state['latest_wb'] = wb_bytes
                        rev = hashlib.sha256(op_id.encode()).hexdigest()
                        meta_rev = 'meta-' + op_id[:8]
                        state['latest_rev'] = rev
                        state['latest_meta_rev'] = meta_rev
                        state['latest_manifest'] = copy.deepcopy(payload['manifest'])
                        receipt = {
                            'id': 'cloud-pdf-1', 'source': 'cloud-pdf-1', 'workbook': 'cloud-wb-1',
                            'projectKey': payload['project_key'], 'revision': rev, 'metadata_revision': meta_rev,
                            'name': payload['name'], 'kind': 'pdf',
                            'files': {
                                'source': {'id': 'cloud-pdf-1', 'size': str(payload['files']['source']['size']), 'md5Checksum': payload['files']['source']['md5'], 'sha256Checksum': payload['files']['source']['sha256']},
                                'workbook': {'id': 'cloud-wb-1', 'size': str(payload['files']['workbook']['size']), 'md5Checksum': payload['files']['workbook']['md5'], 'sha256Checksum': payload['files']['workbook']['sha256']},
                            },
                        }
                        state['receipts'][op_id] = receipt
                        return receipt
                    if path.startswith('/projects/') and '/metadata' in path:
                        lm = state['latest_manifest'] or {}
                        return {
                            'name': lm.get('name', plan['name']),
                            'sectors': copy.deepcopy(lm.get('sectors', [])),
                            'display_settings': copy.deepcopy(lm.get('display_settings', {})),
                            'markers': copy.deepcopy(lm.get('markers', [])),
                            'sheets': copy.deepcopy(lm.get('sheets', [])),
                            'source': 'tenant',
                        }
                    if path.startswith('/projects/'):
                        return {
                            'id': 'cloud-pdf-1', 'source': 'cloud-pdf-1', 'workbook': 'cloud-wb-1',
                            'projectKey': op.entity, 'revision': state['latest_rev'],
                            'metadata_revision': state['latest_meta_rev'],
                            'name': plan['name'], 'kind': 'pdf', 'can_edit': True,
                            'source_md5': hashlib.md5(pdf_bytes).hexdigest(), 'source_size': len(pdf_bytes),
                            'workbook_md5': hashlib.md5(state['latest_wb']).hexdigest(),
                            'sourceMetadata': {'id': 'cloud-pdf-1', 'md5Checksum': hashlib.md5(pdf_bytes).hexdigest(), 'size': str(len(pdf_bytes))},
                            'workbookMetadata': {'id': 'cloud-wb-1', 'md5Checksum': hashlib.md5(state['latest_wb']).hexdigest(), 'size': str(len(state['latest_wb']))},
                        }
                    if path == '/files/cloud-wb-1':
                        Path(kwargs['output']).write_bytes(state['latest_wb'])
                        return {}
                    raise AssertionError((method, path))

            work = publication.context()
            with patch('android_runtime.publication.SessionClient', FakeClient):
                res = publication.synchronize(work)
            assert res['count'] == 0, res
            wb_puts = [c for c in state['calls'] if c[0] == 'PUT' and c[1].endswith('/upload/workbook')]
            assert len(wb_puts) == 1, wb_puts
            # Validate single-pass attach_manifest output against PWA cloud-workbook.js
            root = Path(temporary)
            (root / 'uploaded.xlsx').write_bytes(state['latest_wb'])
            (root / 'source.pdf').write_bytes(pdf_bytes)
            subprocess.run([
                'node', str(ROOT / 'tests/verify_pwa_fixture.js'),
                str(ROOT.parent / 'proyectomobile/scripts/cloud-workbook.js'),
                str(root / 'uploaded.xlsx'), str(root / 'source.pdf'), op.entity,
            ], check=True)
            ref = RemoteReference.objects.get(pk=op.entity)
            assert ref.metadata.get('local_workbook_sha256')
            assert ref.metadata.get('remote_workbook_info', {}).get('md5')
            assert ref.metadata.get('source_sha256') == hashlib.sha256(pdf_bytes).hexdigest()

            # 3. Subsequent sector edit (unchanged Excel) uses metadata_only=True in 1 HTTP call
            state['calls'].clear()
            sector_v2 = {**sector, 'x': 350, 'name': 'Sector A Editado'}
            call(plan['sectors_url'], {'action': 'save', 'sector': sector_v2, 'previous': sector})
            call(plan['save_project_url'], {})
            with patch('android_runtime.portable.attach_manifest', side_effect=AssertionError('attach_manifest must be skipped')), \
                 patch('android_runtime.publication.SessionClient', FakeClient):
                res2 = publication.synchronize(work)
            assert res2['count'] == 0, res2
            assert len(state['calls']) == 1, state['calls']
            assert state['calls'][0][1] == '/publications/begin'
            assert state['calls'][0][2].get('metadata_only') is True

            # 4. require_workbook fallback uploads full workbook seamlessly
            state['calls'].clear()
            state['require_stub_once'] = True
            sector_v3 = {**sector_v2, 'y': 340}
            call(plan['sectors_url'], {'action': 'save', 'sector': sector_v3, 'previous': sector_v2})
            call(plan['save_project_url'], {})
            with patch('android_runtime.publication.SessionClient', FakeClient):
                res3 = publication.synchronize(work)
            assert res3['count'] == 0, res3
            assert any(c[1] == '/publications/begin' and c[2].get('metadata_only') is True for c in state['calls'])
            assert any(c[1] == '/publications/begin' and not c[2].get('metadata_only') for c in state['calls'])
            assert any(c[0] == 'PUT' and c[1].endswith('/upload/workbook') for c in state['calls'])
            assert any(c[1] == '/publications/commit' for c in state['calls'])

            # 5. Explicit export (download_project & download_saved_project) generates fresh .planproj WITHOUT queuing ops
            ops_before_export = PendingOperation.objects.count()
            saved.refresh_from_db()
            exp1 = call(plan['export_project_url'])
            assert Path(exp1['file']).is_file()
            with zipfile.ZipFile(exp1['file']) as zf:
                exported_manifest = json.loads(zf.read('manifest.json'))
                assert exported_manifest['sectors'][0]['name'] == 'Sector A Editado'
                assert exported_manifest['sectors'][0]['y'] == 340
            assert PendingOperation.objects.count() == ops_before_export
            stored_ref = SavedProject.objects.filter(pk=saved.pk).values_list('content', flat=True).get()
            assert stored_ref.endswith('.planproj'), stored_ref

            exp2 = call(f'/api/projects/saved/{saved.pk}/download/')
            assert Path(exp2['file']).is_file()
            assert PendingOperation.objects.count() == ops_before_export

            # 6. Verify 3-way rebase works directly on manifest_v1 operations
            sector_v4 = {**sector_v3, 'x': 380}
            call(plan['sectors_url'], {'action': 'save', 'sector': sector_v4, 'previous': sector_v3})
            call(plan['save_project_url'], {})
            rebase_op = PendingOperation.objects.get(kind='project', state='pending')
            state['latest_rev'] = 'remote-rev-drift'
            state['latest_meta_rev'] = 'remote-meta-drift'
            with patch('android_runtime.publication.SessionClient', FakeClient):
                rebased = publication._try_rebase_project_operation(
                    rebase_op, work, FakeClient(session), work['alias'], lambda *_: None,
                )
            assert rebased is True
            rebase_op.refresh_from_db()
            assert rebase_op.payload.get('snapshot_format') == 'manifest_v1'
            assert rebase_op.payload.get('content') == ''
            assert rebase_op.payload.get('base_revision') == 'remote-rev-drift'

            # 7. Legacy .planproj queued operation still publishes cleanly
            legacy_op_bytes = real_export('pdf', PdfPlan.objects.get(pk=plan['id']))
            from mobileApp.file_content import write_content
            legacy_ref = write_content(legacy_op_bytes, 'planproj')
            PendingOperation.objects.filter(pk=rebase_op.pk).update(state='done')
            legacy_op = PendingOperation.objects.create(
                entity=rebase_op.entity,
                kind='project',
                payload={
                    'saved_id': saved.pk, 'content': legacy_ref, 'saved_at': saved.saved_at.isoformat(),
                    'kind': 'pdf', 'plan_id': plan['id'], 'name': plan['name'],
                    'live': True, 'base_revision': state['latest_rev'],
                    'company_id': identity['company_id'], 'principal_id': identity['principal_id'],
                },
            )
            state['calls'].clear()
            with patch('android_runtime.publication.SessionClient', FakeClient):
                res_leg = publication.synchronize(work, only_ids=[legacy_op.pk])
            assert res_leg['count'] == 0, res_leg
            assert any(c[1] == '/publications/commit' for c in state['calls'])

            print('PASS: manifest_autosave_and_export_smoke')
        finally:
            from django.db import connections
            connections.close_all()
            logging.shutdown()


if __name__ == '__main__':
    run()
