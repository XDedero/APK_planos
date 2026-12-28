"""End-to-end smoke for Excel static values, .xls borders/charts, compression, pre-staging, auto_save fast paths, health signal, and UX fixes."""
import base64
import copy
import hashlib
import io
import json
import mimetypes
import os
import random
import re
import secrets
import struct
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4
from xml.etree import ElementTree as ET
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))

from openpyxl import Workbook, load_workbook
from openpyxl.drawing.image import Image as OpenpyxlImage
from openpyxl.styles import Border, Side
from PIL import Image as PillowImage
from playwright.sync_api import expect, sync_playwright
from pypdf import PdfWriter

from android_runtime import engine, publication
from android_runtime.cloud import CloudError


def _biff_record(rec_id, payload=b''):
    return struct.pack('<HH', rec_id, len(payload)) + payload


def _biff_unicode_8(text):
    raw = text.encode('latin1')
    return struct.pack('<BB', len(raw), 0) + raw


def _biff_unicode_16(text):
    raw = text.encode('latin1')
    return struct.pack('<HB', len(raw), 0) + raw


def _wrap_ole2_workbook(stream_bytes):
    data = stream_bytes.ljust(max(4096, ((len(stream_bytes) + 511) // 512) * 512), b'\x00')
    data_sectors = len(data) // 512
    fat = [0xFFFFFFFD, 0xFFFFFFFE]
    for i in range(data_sectors):
        fat.append(0xFFFFFFFE if i == data_sectors - 1 else 2 + i + 1)
    while len(fat) < 128:
        fat.append(0xFFFFFFFF)
    fat_sector = struct.pack('<128I', *fat[:128])

    def make_dir_entry(name, obj_type, child_id, start_sec, size):
        u_name = (name + '\x00').encode('utf-16-le')
        return struct.pack(
            '<64sHBBIII16sIQQIII',
            u_name.ljust(64, b'\x00'), len(u_name), obj_type, 1,
            0xFFFFFFFF, 0xFFFFFFFF, child_id,
            b'\x00' * 16, 0, 0, 0,
            start_sec, size, 0,
        )

    dir_sector = (
        make_dir_entry('Root Entry', 5, 1, 0xFFFFFFFE, 0)
        + make_dir_entry('Workbook', 2, 0xFFFFFFFF, 2, len(data))
        + b'\x00' * 256
    )
    difat = [0] + [0xFFFFFFFF] * 108
    header = struct.pack(
        '<8s16sHHHHH6sIIIIIIIII',
        b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1',
        b'\x00' * 16,
        0x003E, 0x0003, 0xFFFE, 9, 6, b'\x00' * 6,
        0, 1, 1, 0, 4096, 0xFFFFFFFE, 0, 0xFFFFFFFE, 0,
    ) + struct.pack('<109I', *difat)
    assert len(header) == 512
    return header + fat_sector + dir_sector + data


def build_rich_biff8_xls():
    png_buf = io.BytesIO()
    PillowImage.new('RGB', (16, 12), 'navy').save(png_buf, format='PNG')
    png_bytes = png_buf.getvalue()

    blip_payload = b'\x11' * 16 + b'\xff' + png_bytes
    blip_rec = struct.pack('<HHI', 0x6E00, 0xF01E, len(blip_payload)) + blip_payload
    bse_body = struct.pack('<BB16sHIIIbbbb', 6, 6, b'\x22' * 16, 0xFF, len(blip_rec), 1, 0, 0, 0, 0, 0) + blip_rec
    bse_rec = struct.pack('<HHI', 0x0062, 0xF007, len(bse_body)) + bse_body
    bstore = struct.pack('<HHI', 0x001F, 0xF001, len(bse_rec)) + bse_rec
    dgg = struct.pack('<HHI', 0x000F, 0xF000, len(bstore)) + bstore

    palette_colors = [(255, 0, 0, 0), (0, 0, 255, 0), (255, 255, 0, 0)] + [(0, 0, 0, 0)] * 53
    palette_payload = struct.pack('<H', len(palette_colors)) + b''.join(struct.pack('<BBBB', *c) for c in palette_colors)

    def xf_record(*, top=0, right=0, bottom=0, left=0, top_col=64, right_col=64, bottom_col=64, left_col=64, fill_col=64, fls=0, style_xf=False):
        grbit = 0x0004 if style_xf else 0x0000
        used = 0x7C if not style_xf else 0x00
        borders_style = (left & 0xF) | ((right & 0xF) << 4) | ((top & 0xF) << 8) | ((bottom & 0xF) << 12)
        borders_col1 = (left_col & 0x7F) | ((right_col & 0x7F) << 7)
        borders_col2 = (top_col & 0x7F) | ((bottom_col & 0x7F) << 7) | ((fls & 0x3F) << 26)
        fill_pair = (fill_col & 0x7F) | (65 << 7)
        return _biff_record(0x00E0, struct.pack(
            '<HHHBBBBHHIH',
            0, 0, grbit, 0x20, 0, 0, used,
            borders_style, borders_col1, borders_col2, fill_pair,
        ))

    def font_record(name='Arial', bold=False):
        return _biff_record(0x0031, struct.pack(
            '<HHHHHBBB',
            200, 1 if bold else 0, 0x7FFF, 700 if bold else 400, 0, 0, 0, 0,
        ) + b'\x00' + _biff_unicode_8(name))

    globals_parts = [
        _biff_record(0x0809, struct.pack('<HHHHII', 0x0600, 0x0005, 0, 0, 0, 0)),
        _biff_record(0x0042, struct.pack('<H', 1200)),
        _biff_record(0x0022, struct.pack('<H', 0)),
        font_record('Arial', False),
        font_record('Arial', True),
        font_record('Arial', False),
        font_record('Arial', False),
        font_record('Arial', False),
    ]
    for _ in range(15):
        globals_parts.append(xf_record(style_xf=True))
    globals_parts.append(xf_record(style_xf=False))
    globals_parts.append(xf_record(top=1, right=2, bottom=6, left=3, top_col=8, right_col=9, bottom_col=8, left_col=9, fill_col=10, fls=1))
    globals_parts.append(xf_record(top=5, left=5, top_col=9, left_col=9))
    globals_parts.append(xf_record(bottom=5, right=5, bottom_col=8, right_col=8))
    globals_parts.append(_biff_record(0x0092, palette_payload))
    globals_parts.append(_biff_record(0x01AE, struct.pack('<HH', 1, 0x0401)))
    globals_parts.append(_biff_record(0x0017, struct.pack('<HHHH', 1, 0, 0, 0)))
    globals_parts.append(_biff_record(0x00EB, dgg))

    prefix = b''.join(globals_parts)
    boundsheet_placeholder = _biff_record(0x0085, struct.pack('<IH', 0, 0) + _biff_unicode_8('Ficha'))
    eof_rec = _biff_record(0x000A)
    sheet_bof_offset = len(prefix) + len(boundsheet_placeholder) + len(eof_rec)
    boundsheet_rec = _biff_record(0x0085, struct.pack('<IH', sheet_bof_offset, 0) + _biff_unicode_8('Ficha'))
    globals_bytes = prefix + boundsheet_rec + eof_rec

    def msodrawing_rec(col1, row1, col2, row2, pib=None):
        anchor_data = struct.pack('<HHHHHHHHH', 0, col1, 0, row1, 0, col2, 0, row2, 0)
        atoms = struct.pack('<HHI', 0x0000, 0xF010, len(anchor_data)) + anchor_data
        if pib is not None:
            opt_data = struct.pack('<HI', 0x0104, pib)
            atoms = struct.pack('<HHI', 0x0013, 0xF00B, len(opt_data)) + opt_data + atoms
        sp_cont = struct.pack('<HHI', 0x000F, 0xF004, len(atoms)) + atoms
        return _biff_record(0x00EC, sp_cont)

    def obj_rec(ot):
        ft_cmo = struct.pack('<HHHHHH', 0x0015, 18, ot, 1, 0x6011, 0) + b'\x00' * 12
        ft_end = struct.pack('<HH', 0x0000, 0)
        return _biff_record(0x005D, ft_cmo + ft_end)

    def ai_area(link_type, ixti, r1, r2, c1, c2):
        rgce = struct.pack('<BHHHHH', 0x3B, ixti, r1, r2, c1, c2)
        return _biff_record(0x1051, struct.pack('<BBHHH', link_type, 2, 0, 0, len(rgce)) + rgce)

    chart_parts = [
        _biff_record(0x0809, struct.pack('<HHHHII', 0x0600, 0x0020, 0, 0, 0, 0)),
        _biff_record(0x1002, struct.pack('<IIII', 0, 0, 4000, 3000)),
        _biff_record(0x1033),
        _biff_record(0x1025, b'\x00' * 32),
        _biff_record(0x1033),
        _biff_record(0x1027, struct.pack('<HHH', 1, 0, 0)),
        _biff_record(0x100D, struct.pack('<H', 0) + _biff_unicode_8('Mediciones')),
        _biff_record(0x1034),
        _biff_record(0x1015, b'\x00' * 20),
        _biff_record(0x1035),
        _biff_record(0x1014, b'\x00' * 20),
        _biff_record(0x1033),
        _biff_record(0x1017, struct.pack('<hhH', 0, 150, 0)),
        _biff_record(0x1034),
        _biff_record(0x1003, struct.pack('<HHHHHH', 1, 1, 2, 2, 1, 0)),
        _biff_record(0x1033),
        _biff_record(0x100D, struct.pack('<H', 0) + _biff_unicode_8('Corriente')),
        ai_area(1, 0, 1, 2, 1, 1),
        ai_area(2, 0, 1, 2, 0, 0),
        _biff_record(0x1034),
        _biff_record(0x1034),
        _biff_record(0x000A),
    ]
    formula_payload = struct.pack('<HHHdHIH', 1, 2, 16, 30.0, 0, 0, 0)
    sheet_parts = [
        _biff_record(0x0809, struct.pack('<HHHHII', 0x0600, 0x0010, 0, 0, 0, 0)),
        _biff_record(0x0200, struct.pack('<IIHHH', 0, 6, 0, 5, 0)),
        _biff_record(0x0204, struct.pack('<HHH', 0, 0, 17) + _biff_unicode_16('ENCABEZADO')),
        _biff_record(0x0201, struct.pack('<HHH', 0, 3, 18)),
        _biff_record(0x0204, struct.pack('<HHH', 1, 0, 16) + _biff_unicode_16('M1')),
        _biff_record(0x0203, struct.pack('<HHHd', 1, 1, 16, 15.0)),
        _biff_record(0x0006, formula_payload),
        _biff_record(0x0204, struct.pack('<HHH', 2, 0, 15) + _biff_unicode_16('M2')),
        _biff_record(0x0203, struct.pack('<HHHd', 2, 1, 15, 25.0)),
        _biff_record(0x0201, struct.pack('<HHH', 2, 3, 16)),
        _biff_record(0x00E5, struct.pack('<HHHHH', 1, 0, 0, 0, 3)),
        msodrawing_rec(4, 1, 6, 5, pib=1),
        obj_rec(0x0008),
        msodrawing_rec(0, 5, 6, 16),
        obj_rec(0x0005),
        *chart_parts,
        _biff_record(0x000A),
    ]
    return _wrap_ole2_workbook(globals_bytes + b''.join(sheet_parts))


def build_formula_xlsx():
    wb = Workbook()
    ws = wb.active
    ws.title = 'Motor'
    ws['A1'] = 10
    ws['B1'] = '=A1*3'
    ws['C1'] = '=CONCAT("M",A1)'
    ws['D1'] = '=A1>5'
    ws['E1'] = '=A1+99'
    ws['B1'].border = Border(
        top=Side('thin', '000000'), right=Side('medium', 'FF0000'),
        bottom=Side('double', '000000'), left=Side('dashed', '0000FF'),
    )
    raw = io.BytesIO()
    wb.save(raw)
    wb.close()

    patched = io.BytesIO()
    with ZipFile(io.BytesIO(raw.getvalue())) as src, ZipFile(patched, 'w') as dst:
        for info in src.infolist():
            data = src.read(info.filename)
            if info.filename == 'xl/worksheets/sheet1.xml':
                data = re.sub(
                    rb'<c r="B1"([^>]*)><f>.*?</f>(?:<v\s*/>)?</c>',
                    rb'<c r="B1"\1><f>A1*3</f><v>30</v></c>',
                    data,
                )
                data = re.sub(
                    rb'<c r="C1"([^>]*)><f>.*?</f>(?:<v\s*/>)?</c>',
                    rb'<c r="C1" t="str"\1><f>CONCAT("M",A1)</f><v>M10</v></c>',
                    data,
                )
                data = re.sub(
                    rb'<c r="D1"([^>]*)><f>.*?</f>(?:<v\s*/>)?</c>',
                    rb'<c r="D1" t="b"\1><f>A1&gt;5</f><v>1</v></c>',
                    data,
                )
            dst.writestr(info, data)
        dst.writestr('xl/calcChain.xml', b'<calcChain xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"/>')
    return patched.getvalue()


def build_heavy_image_xlsx(tmpdir):
    rng = random.Random(42)
    big_img = PillowImage.frombytes('RGB', (1600, 900), bytes(rng.getrandbits(8) for _ in range(1600 * 900 * 3)))
    big_path = Path(tmpdir) / 'heavy.png'
    big_img.save(big_path, format='PNG')
    assert big_path.stat().st_size > 250_000, big_path.stat().st_size

    tiny_path = Path(tmpdir) / 'tiny.png'
    PillowImage.new('RGB', (16, 16), 'teal').save(tiny_path, format='PNG')

    wb = Workbook()
    ws = wb.active
    ws.title = 'Foto'
    ws['A1'] = 'Motor Con Foto'
    ws.add_image(OpenpyxlImage(str(big_path)), 'B2')
    ws.add_image(OpenpyxlImage(str(tiny_path)), 'A5')
    out = io.BytesIO()
    wb.save(out)
    wb.close()
    return out.getvalue()


def build_pdf_bytes():
    buf = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    writer.write(buf)
    return buf.getvalue()


def make_fake_cloud(upload_delay=0.0):
    state = {
        'transfers': {},
        'begins': {},
        'receipts': {},
        'published_sources': {},
        'calls': [],
        'health_mode': 'ok',
        'health_delay': 0.0,
    }

    class FakeClient:
        def __init__(self, session):
            self.session = copy.deepcopy(session)

        def request(self, path, data=None, **kwargs):
            method = kwargs.get('method', 'POST' if data is not None else 'GET')
            state['calls'].append((method, path))
            if path == '/publications/begin':
                key = data['operation_id']
                state['begins'][key] = data
                if key in state['receipts']:
                    return {'committed': True, 'receipt': state['receipts'][key]}
                if data.get('metadata_only'):
                    receipt = {
                        'id': 'cloud-pdf-1',
                        'source': 'cloud-pdf-1',
                        'workbook': 'cloud-wb-1',
                        'projectKey': data['project_key'],
                        'revision': hashlib.sha256(key.encode()).hexdigest(),
                        'name': data['name'],
                        'kind': 'pdf',
                        'files': {
                            'source': {'size': str(data['files']['source']['size']), 'md5Checksum': data['files']['source']['md5'], 'sha256Checksum': data['files']['source']['sha256']},
                            'workbook': {'size': str(data['files']['workbook']['size']), 'md5Checksum': data['files']['workbook']['md5'], 'sha256Checksum': data['files']['workbook']['sha256']},
                        },
                    }
                    state['receipts'][key] = receipt
                    return {'committed': True, 'receipt': receipt}
                return {'operation_id': key}
            if '/upload/' in path:
                key = path.split('/')[2]
                role = path.rsplit('/', 1)[-1]
                project_key = state['begins'][key]['project_key']
                if role == 'source' and project_key in state['published_sources']:
                    raise AssertionError('Updating an existing project must not call /upload/source at all')
                parts = state['transfers'].setdefault((key, role), bytearray())
                if method == 'PUT':
                    if upload_delay:
                        time.sleep(upload_delay)
                    start = int(kwargs['extra_headers']['Content-Range'].split()[1].split('-')[0])
                    assert start == len(parts), (start, len(parts))
                    parts.extend(kwargs['binary'])
                return {'offset': len(parts)}
            if path == '/publications/commit':
                key = data['operation_id']
                payload = state['begins'][key]
                source = state['published_sources'].get(payload['project_key'])
                if source is None:
                    source = bytes(state['transfers'][(key, 'source')])
                assert hashlib.md5(source).hexdigest() == payload['files']['source']['md5']
                assert hashlib.md5(state['transfers'][(key, 'workbook')]).hexdigest() == payload['files']['workbook']['md5']
                state['published_sources'][payload['project_key']] = source
                receipt = {
                    'id': 'cloud-pdf-1',
                    'source': 'cloud-pdf-1',
                    'workbook': 'cloud-wb-1',
                    'projectKey': payload['project_key'],
                    'revision': hashlib.sha256(key.encode()).hexdigest(),
                    'name': payload['name'],
                    'kind': 'pdf',
                    'files': {
                        'source': {'size': str(payload['files']['source']['size']), 'md5Checksum': payload['files']['source']['md5'], 'sha256Checksum': payload['files']['source']['sha256']},
                        'workbook': {'size': str(payload['files']['workbook']['size']), 'md5Checksum': payload['files']['workbook']['md5'], 'sha256Checksum': payload['files']['workbook']['sha256']},
                    },
                }
                state['receipts'][key] = receipt
                return receipt
            if path.startswith('/projects/'):
                return {'projects': []}
            raise AssertionError(f'Unexpected cloud path: {method} {path}')

    def fake_cloud_request(path, data=None, **kwargs):
        if path == '/health':
            if state['health_delay']:
                time.sleep(state['health_delay'])
            if state['health_mode'] == 'error':
                raise CloudError('Sin conexión con la nube.', 503)
            return {'ok': True}
        if path == '/projects':
            return {'projects': []}
        if path.startswith('/projects/') and '?meta=version' in path:
            return {'revision': 'rev-none', 'permissions': {'level': 'full'}}
        if path.endswith('/auto-save'):
            return {'ok': True, 'auto_save': bool((data or {}).get('auto_save'))}
        return {'ok': True}

    return state, FakeClient, fake_cloud_request


def run():
    with tempfile.TemporaryDirectory(prefix='planos-xls-autosave-', ignore_cleanup_errors=True) as directory:
        engine.initialize(directory, json.dumps({
            'apiBase': 'https://test.supabase.co/functions/v1/mobile-api',
            'automaticSync': True,
        }))
        identity = {
            'principal_id': 'ux-admin',
            'company_id': str(uuid4()),
            'username': 'company_owner',
            'rut': '12345678-5',
            'first_name': 'Prueba',
            'last_name': 'APK',
            'role': 'administrator',
            'primary_administrator': True,
            'company_name': 'Empresa Prueba',
            'base_color': '#126e45',
        }
        session = {'user': identity, 'access_token': 'test-token', 'offline_until': time.time() + 86400}
        engine.activate(session)
        engine.resource('/')

        from django.core.files.uploadedfile import SimpleUploadedFile
        from mobileApp.button_import import compress_workbook_images, inspect_button_file
        from mobileApp.models import ButtonCategory, LivePlanState, SavedProject
        from mobileApp.workbook_charts import render_chart
        from mobileApp.workbook_service import document_sheets, read_cells
        from mobileApp.xls_converter import xls_to_xlsx
        from android_runtime.models import PendingOperation

        cat_obj, _ = ButtonCategory.objects.get_or_create(name='Equipos Test', defaults={'maintenance_required': False})

        def dispatch_raw(url, body=None, multipart=None, headers=None):
            req = {
                'url': url,
                'method': 'POST' if (body is not None or multipart is not None) else 'GET',
                'headers': {'Content-Type': 'application/json', **(headers or {})},
            }
            if body is not None:
                req['body'] = json.dumps(body)
            if multipart is not None:
                req['multipart'] = multipart
            return json.loads(engine.dispatch(json.dumps(req)))

        def call(url, body=None, multipart=None, headers=None):
            res = dispatch_raw(url, body=body, multipart=multipart, headers=headers)
            assert res['status'] < 400, (url, res)
            return json.loads(res['text']) if 'application/json' in res['headers'].get('Content-Type', '') else res

        # --- 1. .xlsx formula flattening ---
        formula_xlsx = build_formula_xlsx()
        cleaned, selected = inspect_button_file(SimpleUploadedFile('ficha.xlsx', formula_xlsx))
        assert selected == 'Motor'
        with ZipFile(io.BytesIO(cleaned)) as zf:
            assert 'xl/calcChain.xml' not in zf.namelist()
            assert b'<f>' not in zf.read('xl/worksheets/sheet1.xml')
        wb = load_workbook(io.BytesIO(cleaned), data_only=False)
        try:
            assert wb['Motor']['B1'].value == 30
            assert wb['Motor']['C1'].value == 'M10'
            assert wb['Motor']['D1'].value is True
            assert wb['Motor']['E1'].value is None
        finally:
            wb.close()
        cells = {(c['row'], c['col']): c for c in read_cells(cleaned, 'Motor', 1, 1, 1, 5)['cells']}
        assert cells[1, 2]['style']['borderTop'] == '1px solid #000000'
        assert cells[1, 2]['style']['borderRight'] == '2px solid #FF0000'
        assert cells[1, 2]['style']['borderBottom'] == '3px double #000000'
        assert cells[1, 2]['style']['borderLeft'] == '1px dashed #0000FF'
        assert not document_sheets(cleaned)[0]['layout'].get('has_formulas')
        print('[OK] 1. .xlsx formula flattening & 4-sided borders')

        # --- 2. Legacy .xls (BIFF8 + Excel 2003 XML) borders, merged borders, image, SVG charts ---
        biff_xls = build_rich_biff8_xls()
        converted = xls_to_xlsx(biff_xls)
        wb = load_workbook(io.BytesIO(converted), data_only=False)
        try:
            ws = wb['Ficha']
            assert ws['A1'].value == 'ENCABEZADO'
            assert ws['A2'].value == 'M1'
            assert ws['B2'].value == 15
            assert ws['C2'].value == 30
        finally:
            wb.close()
        layout = document_sheets(converted)[0]['layout']
        assert not layout.get('has_formulas')
        assert len(layout['images']) == 1 and layout['images'][0]['src'].startswith('data:image/png;base64,')
        assert len(layout['charts']) == 1 and layout['charts'][0]['src'].startswith('data:image/svg+xml;base64,')
        biff_cells = {(c['row'], c['col']): c for c in read_cells(converted, 'Ficha', 1, 1, 4, 5)['cells']}
        for side in ('borderTop', 'borderRight', 'borderBottom', 'borderLeft'):
            assert side in biff_cells[1, 1]['style'], biff_cells[1, 1]['style']
        assert biff_cells[2, 1]['style']['borderTop'] == '1px solid #FF0000'
        assert biff_cells[2, 1]['style']['borderRight'] == '2px solid #0000FF'
        assert biff_cells[2, 1]['style']['borderBottom'] == '3px double #FF0000'
        assert biff_cells[2, 1]['style']['borderLeft'] == '1px dashed #0000FF'
        assert biff_cells[2, 1]['style']['backgroundColor'] == '#FFFF00'

        xml_xls = b"""<?xml version="1.0"?>
        <Workbook xmlns="urn:schemas-microsoft-com:office:spreadsheet" xmlns:ss="urn:schemas-microsoft-com:office:spreadsheet">
          <Styles><Style ss:ID="box"><Borders>
            <Border ss:Position="Top" ss:LineStyle="Continuous" ss:Weight="1" ss:Color="#112233"/>
            <Border ss:Position="Right" ss:LineStyle="Continuous" ss:Weight="2" ss:Color="#445566"/>
            <Border ss:Position="Bottom" ss:LineStyle="Double" ss:Color="#778899"/>
            <Border ss:Position="Left" ss:LineStyle="Dash" ss:Color="#AABBCC"/>
          </Borders></Style></Styles>
          <Worksheet ss:Name="Datos"><Table><Row>
            <Cell ss:StyleID="box" ss:Formula="=10+20"><Data ss:Type="Number">30</Data></Cell>
          </Row></Table></Worksheet>
        </Workbook>"""
        xml_xlsx = xls_to_xlsx(xml_xls)
        x_cells = read_cells(xml_xlsx, 'Datos', 1, 1, 1, 1)['cells']
        assert x_cells[0]['value'] == 30
        assert x_cells[0]['style']['borderTop'] == '1px solid #112233'
        assert x_cells[0]['style']['borderRight'] == '2px solid #445566'
        assert x_cells[0]['style']['borderBottom'] == '3px double #778899'
        assert x_cells[0]['style']['borderLeft'] == '1px dashed #AABBCC'

        chart_wb = Workbook()
        chart_wb.active.title = 'Hoja1'
        for chart_xml in (
            b'<c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><c:chart><c:plotArea><c:barChart><c:barDir val="col"/><c:grouping val="clustered"/><c:ser><c:idx val="0"/><c:order val="0"/><c:val><c:numLit><c:ptCount val="2"/><c:pt idx="0"><c:v>10</c:v></c:pt><c:pt idx="1"><c:v>20</c:v></c:pt></c:numLit></c:val></c:ser></c:barChart></c:plotArea></c:chart></c:chartSpace>',
            b'<c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><c:chart><c:plotArea><c:pieChart><c:ser><c:idx val="0"/><c:order val="0"/><c:val><c:numLit><c:ptCount val="2"/><c:pt idx="0"><c:v>30</c:v></c:pt><c:pt idx="1"><c:v>70</c:v></c:pt></c:numLit></c:val></c:ser></c:pieChart></c:plotArea></c:chart></c:chartSpace>',
            b'<c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><c:chart><c:plotArea><c:areaChart><c:ser><c:idx val="0"/><c:order val="0"/><c:val><c:numLit><c:ptCount val="2"/><c:pt idx="0"><c:v>4</c:v></c:pt><c:pt idx="1"><c:v>8</c:v></c:pt></c:numLit></c:val></c:ser></c:areaChart></c:plotArea></c:chart></c:chartSpace>',
            b'<c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><c:chart><c:plotArea><c:scatterChart><c:ser><c:idx val="0"/><c:order val="0"/><c:xVal><c:numLit><c:ptCount val="2"/><c:pt idx="0"><c:v>1</c:v></c:pt><c:pt idx="1"><c:v>3</c:v></c:pt></c:numLit></c:xVal><c:yVal><c:numLit><c:ptCount val="2"/><c:pt idx="0"><c:v>2</c:v></c:pt><c:pt idx="1"><c:v>6</c:v></c:pt></c:numLit></c:yVal></c:ser></c:scatterChart></c:plotArea></c:chart></c:chartSpace>',
        ):
            svg = render_chart(ET.fromstring(chart_xml), chart_wb, 320, 220)
            assert svg and ET.fromstring(svg).tag.endswith('svg')
        chart_wb.close()
        print('[OK] 2. BIFF8 & XML .xls borders, merged outer borders, images, and multi-type SVG charts')

        # --- 3. Pillow raster compression ---
        heavy_xlsx = build_heavy_image_xlsx(directory)
        compressed = compress_workbook_images(heavy_xlsx)
        assert len(compressed) < len(heavy_xlsx) * 0.5, (len(heavy_xlsx), len(compressed))
        with ZipFile(io.BytesIO(compressed)) as zf:
            media = [n for n in zf.namelist() if n.startswith('xl/media/')]
            assert any(n.endswith('.jpg') for n in media), media
            assert any(n.endswith('.png') for n in media), media
        comp_layout = document_sheets(compressed)[0]['layout']
        assert len(comp_layout['images']) == 2
        print(f'[OK] 3. Pillow raster image compression ({len(heavy_xlsx)} -> {len(compressed)} bytes)')

        # --- 4 & 5. Pre-staging + single-step live attach + auto_save + publication fast paths ---
        cloud_state, FakeClient, fake_cloud_request = make_fake_cloud()
        pdf_bytes = build_pdf_bytes()
        with patch('android_runtime.publication.SessionClient', FakeClient), \
                patch('android_runtime.publication.schedule', lambda: None), \
                patch('mobileApp.live_plans.queue_backup', lambda pk, immediate=False: None), \
                patch('android_runtime.hooks.android_queue_backup', lambda pk, immediate=False: None), \
                patch('android_runtime.cloud.request', side_effect=fake_cloud_request):
            engine.upload_chunk('a' * 32, base64.b64encode(pdf_bytes).decode())
            imported = call('/api/pdf/plans/import/', multipart=[
                {'name': 'file', 'file': 'a' * 32, 'filename': 'Planta.pdf', 'type': 'application/pdf'},
            ])
            plan = imported.get('plan', imported)
            call(plan['save_project_url'], {})
            work = publication.context()
            pub1 = publication.synchronize(work)
            assert not pub1['retry'] and pub1['count'] == 0
            assert SavedProject.objects.get().cloud_status == 'synced'
            op_id_1 = next(iter(cloud_state['begins']))
            assert ('GET', f'/publications/{op_id_1}/upload/workbook') not in cloud_state['calls']
            assert any(m == 'PUT' and p.endswith('/upload/source') for m, p in cloud_state['calls'])

            toggled = call(plan['auto_save_url'], {'auto_save': True})
            live_plan = toggled['plan']
            assert live_plan['auto_save'] is True and not live_plan['is_draft']

            engine.upload_chunk('b' * 32, base64.b64encode(biff_xls).decode())
            staged = call('/api/pdf/workbooks/stage-upload/', multipart=[
                {'name': 'file', 'file': 'b' * 32, 'filename': 'MotorAntiguo.xls', 'type': 'application/vnd.ms-excel'},
            ])
            assert staged.get('staged_file_id') and staged['sheets'] == ['Ficha']

            cat_id = str(cat_obj.id)
            cloud_state['calls'].clear()
            created_res = dispatch_raw(live_plan['markers_url'], body={
                'page': 1, 'x': 0.35, 'y': 0.35, 'label': 'Bomba XLS',
                'origin': 'upload', 'category_id': cat_id, 'staged_file_id': staged['staged_file_id'],
            })
            assert created_res['status'] in (200, 201), created_res
            live_rev_hdr = next((v for k, v in created_res['headers'].items() if k.lower() == 'x-live-revision'), None)
            assert live_rev_hdr and int(live_rev_hdr) >= 1, created_res['headers']
            created_marker = json.loads(created_res['text'])['marker']
            assert created_marker.get('workbook') and created_marker['sheet_name'], created_marker

            from mobileApp.live_plans import backup
            state_obj = LivePlanState.objects.get(pdf_plan_id=live_plan['id'])
            backup(state_obj.pk)
            created_res2 = dispatch_raw(live_plan['markers_url'], body={
                'page': 1, 'x': 0.55, 'y': 0.45, 'label': 'Bomba 2',
                'origin': 'blank', 'category_id': cat_id,
            })
            assert created_res2['status'] in (200, 201), created_res2
            state_obj.refresh_from_db()
            backup(state_obj.pk)

            pending_live = list(PendingOperation.objects.filter(entity=live_plan['cloud_key'], state='pending').order_by('created_at'))
            assert len(pending_live) == 1 and pending_live[0].payload.get('live') is True, pending_live
            cloud_state['calls'].clear()
            pub2 = publication.synchronize(work)
            assert not pub2['retry'] and pub2['count'] == 0
            source_calls = [(m, p) for m, p in cloud_state['calls'] if p.endswith('/upload/source')]
            assert not source_calls, f'Unexpected /upload/source calls on update: {source_calls}'
            wb_gets = [(m, p) for m, p in cloud_state['calls'] if m == 'GET' and p.endswith('/upload/workbook')]
            assert not wb_gets, f'Unexpected initial GET /upload/workbook: {wb_gets}'
            begin_calls = [(m, p) for m, p in cloud_state['calls'] if p == '/publications/begin']
            assert len(begin_calls) == 1, f'Expected coalesced 1 begin call, got {begin_calls}'
            assert not PendingOperation.objects.filter(entity=live_plan['cloud_key'], state='pending').exists()

            # --- 6. /api/native/health/ ---
            cloud_state['health_mode'] = 'ok'
            h_ok = dispatch_raw('/api/native/health/')
            assert h_ok['status'] == 200
            h_data = json.loads(h_ok['text'])
            assert h_data['ok'] is True and isinstance(h_data['latency_ms'], int)

            cloud_state['health_mode'] = 'error'
            h_err = dispatch_raw('/api/native/health/')
            assert h_err['status'] == 503
            assert json.loads(h_err['text'])['ok'] is False
            cloud_state['health_mode'] = 'ok'
        print('[OK] 4-6. Pre-staging, single-step live attach, coalesced fast publication, and /api/native/health/')

        # --- 7. Playwright preview UX tests ---
        pw_state, PwFakeClient, pw_cloud_request = make_fake_cloud(upload_delay=0.25)
        nonce = secrets.token_urlsafe(24)
        static_root = ROOT / 'android/app/src/main/assets'
        web_root = ROOT / 'web'

        class PreviewHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def respond(self, status, body, headers=None):
                self.send_response(status)
                for key, value in (headers or {}).items():
                    if key.lower() not in ('content-length', 'set-cookie', 'connection'):
                        self.send_header(key, str(value))
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                path = urlsplit(self.path).path
                if path.startswith(('/static/', '/native/')):
                    target = (static_root / path.lstrip('/')) if path.startswith('/static/') else (web_root / path.lstrip('/'))
                    if '..' in path or not target.is_file():
                        self.respond(404, b'Not found')
                        return
                    media = 'application/javascript' if target.suffix in ('.js', '.mjs') else (mimetypes.guess_type(str(target))[0] or 'application/octet-stream')
                    self.respond(200, target.read_bytes(), {'Content-Type': media})
                    return
                result = json.loads(engine.resource('https://appassets.androidplatform.net' + self.path))
                data = Path(result['file']).read_bytes() if 'file' in result else result.get('text', '').encode()
                if 'text/html' in result['headers'].get('Content-Type', ''):
                    shim = (
                        '<script>const pf=window.fetch.bind(window);'
                        'window.PlanosNative={postMessage(m){pf("/__native__",{method:"POST",'
                        'headers:{"Content-Type":"application/json","X-Preview-Session":'
                        + json.dumps(nonce)
                        + '},body:m}).then(r=>r.text()).then(data=>this.onmessage({data}));}};</script>'
                    )
                    data = data.replace(b'<script src="/native/transport.js">', shim.encode() + b'<script src="/native/transport.js">')
                self.respond(result['status'], data, result['headers'])

            def do_POST(self):
                if self.path != '/__native__' or self.headers.get('X-Preview-Session') != nonce:
                    self.respond(403, b'Forbidden')
                    return
                length = int(self.headers.get('Content-Length', '0'))
                data = json.loads(self.rfile.read(length))
                result = {'id': data['id']}
                try:
                    if data['type'] == 'request':
                        request = data['request']
                        u = urlsplit(request['url'])
                        request['url'] = 'https://appassets.androidplatform.net' + u.path + ('?' + u.query if u.query else '')
                        result['result'] = json.loads(engine.dispatch(json.dumps(request)))
                    elif data['type'] == 'upload':
                        result['result'] = engine.upload_chunk(data['file'], data['data'], data.get('last', False), data.get('expectedUser', ''))
                    elif data['type'] == 'sync':
                        result['result'] = json.loads(engine.sync())
                    elif data['type'] == 'app-version':
                        result['result'] = {'version': '0.2.15'}
                    elif data['type'] == 'check-update':
                        result['result'] = {'version': '0.2.15', 'currentVersion': '0.2.15', 'available': False}
                    else:
                        result['error'] = 'unsupported'
                except Exception as exc:
                    result['error'] = str(exc)
                self.respond(200, json.dumps(result).encode(), {'Content-Type': 'application/json'})

        pdf_file = Path(directory) / 'plano_preview.pdf'
        pdf_file.write_bytes(pdf_bytes)
        xlsx_file = Path(directory) / 'ficha_preview.xlsx'
        xlsx_file.write_bytes(formula_xlsx)

        server = ThreadingHTTPServer(('127.0.0.1', 0), PreviewHandler)
        port = server.server_address[1]
        base_url = f'http://127.0.0.1:{port}'
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        if (ROOT / '.tools/playwright').is_dir():
            os.environ.setdefault('PLAYWRIGHT_BROWSERS_PATH', str(ROOT / '.tools/playwright'))

        stage_requests = []
        marker_requests = []
        orig_dispatch = engine.dispatch

        def spying_dispatch(message):
            req = json.loads(message)
            u = urlsplit(req.get('url', ''))
            if u.path == '/api/pdf/workbooks/stage-upload/':
                stage_requests.append(req)
            elif u.path.endswith('/markers/') and req.get('method') == 'POST':
                marker_requests.append(req)
            return orig_dispatch(message)

        try:
            with patch('android_runtime.publication.SessionClient', PwFakeClient), \
                    patch('android_runtime.cloud.request', side_effect=pw_cloud_request), \
                    patch.object(engine, 'dispatch', side_effect=spying_dispatch):
                with sync_playwright() as p:
                    try:
                        browser = p.chromium.launch(headless=True)
                    except Exception:
                        browser = p.chromium.launch(channel='chrome', headless=True)
                    context = browser.new_context(viewport={'width': 1360, 'height': 900})
                    page = context.new_page()
                    errors = []
                    page.on('pageerror', lambda exc: errors.append(str(exc)))
                    page.goto(base_url, wait_until='domcontentloaded', timeout=30000)
                    page.wait_for_function('window.projectWorkspace && window.appSignalMeter', timeout=15000)
                    if not page.evaluate('Boolean(appState.user)'):
                        page.locator('#loginUsername').fill('12345678-5')
                        page.locator('#loginPassword').fill('test-pass')
                        page.locator('#loginForm button[type="submit"]').click()
                    page.wait_for_function('Boolean(appState.user)', timeout=15000)

                    # 7a. Signal meter checks (3, 2, 1, 0) + stays 0 on offline local mutation
                    meter = page.locator('#viewMainMenu [data-signal-meter]')
                    expect(meter).to_be_visible()
                    pw_state['health_mode'] = 'ok'
                    pw_state['health_delay'] = 0.0
                    page.evaluate('() => window.appSignalMeter.probe()')
                    page.wait_for_function('window.appSignalMeter.level === 3')
                    expect(meter).to_have_attribute('data-level', '3')

                    pw_state['health_delay'] = 0.52
                    page.evaluate('() => window.appSignalMeter.probe()')
                    page.wait_for_function('window.appSignalMeter.level === 2')
                    expect(meter).to_have_attribute('data-level', '2')

                    pw_state['health_delay'] = 1.1
                    page.evaluate('() => window.appSignalMeter.probe()')
                    page.wait_for_function('window.appSignalMeter.level === 1')
                    expect(meter).to_have_attribute('data-level', '1')

                    pw_state['health_delay'] = 0.0
                    pw_state['health_mode'] = 'error'
                    page.evaluate('() => window.appSignalMeter.probe()')
                    page.wait_for_function('window.appSignalMeter.level === 0')
                    expect(meter).to_have_attribute('data-level', '0')
                    expect(meter.locator('.sig-slash')).to_be_visible()

                    # Dispatching a local live-operation-response while cloud is down MUST NOT flip meter green
                    page.evaluate("() => window.dispatchEvent(new CustomEvent('live-operation-response', { detail: { revision: 99, offline: false, ok: true } }))")
                    page.wait_for_timeout(80)
                    expect(meter).to_have_attribute('data-level', '0')

                    pw_state['health_mode'] = 'ok'
                    page.evaluate('() => window.appSignalMeter.probe()')
                    page.wait_for_function('window.appSignalMeter.level === 3')

                    # 7b. Import PDF -> mandatory auto_save active (no #btnPdfSavePlan or #pdfAutoSaveToggle), wait for initial sync
                    page.locator('#btnGoToPdfSection').click()
                    page.locator('#pdfFileInput').set_input_files(pdf_file)
                    page.wait_for_function("projectWorkspace.active?.kind === 'pdf' && !projectWorkspace.active.isBusy()", timeout=20000)
                    assert page.locator('#btnPdfSavePlan').count() == 0
                    assert page.locator('#pdfAutoSaveToggle').count() == 0
                    page.wait_for_function('projectWorkspace.active.plan.auto_save === true && !projectWorkspace.active.plan.is_draft', timeout=15000)
                    page.wait_for_function("() => !['pending', 'error'].includes(projectWorkspace.active.plan.cloud_status)", timeout=15000)

                    # 7c. Adding button pre-stages & shows #autoSaveUploadBar BELOW button
                    stage_requests.clear()
                    marker_requests.clear()
                    page.locator('#btnPdfAddMarker').click()
                    page.locator('#newButtonCategory').select_option(label='Equipos Test')
                    page.locator('#newButtonOrigin').select_option('upload')
                    page.locator('#newButtonFile').set_input_files(xlsx_file)
                    deadline = time.time() + 10
                    while not stage_requests and time.time() < deadline:
                        time.sleep(0.05)
                    assert len(stage_requests) >= 1, 'Expected pre-stage request on file selection'
                    page.locator('#btnConfirmNewButton').click()
                    page.wait_for_function('projectWorkspace.active.viewer.placing')
                    page.locator('#pdfViewport').scroll_into_view_if_needed()
                    box = page.locator('#pdfViewport .pdf-plan-page').bounding_box()
                    page.mouse.click(box['x'] + box['width'] * 0.55, box['y'] + box['height'] * 0.35)
                    bar = page.locator('#autoSaveUploadBar')
                    expect(bar).to_be_visible(timeout=5000)
                    page.wait_for_function('projectWorkspace.active.plan.markers.length === 1', timeout=15000)
                    assert len(marker_requests) == 1
                    assert not marker_requests[0].get('multipart'), 'Pre-staged marker creation should not upload file again'
                    live_marker_id = page.evaluate('projectWorkspace.active.plan.markers[0].id')
                    marker_loc = page.locator(f'#pdfViewport .pdf-plan-marker[data-pdf-marker-id="{live_marker_id}"]')
                    expect(marker_loc).to_be_visible()
                    page.evaluate('() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))')
                    m_box = marker_loc.bounding_box()
                    b_box = bar.bounding_box()
                    assert m_box and b_box, (m_box, b_box)
                    assert bar.get_attribute('data-placement') == 'below', bar.get_attribute('data-placement')
                    assert b_box['y'] >= m_box['y'] + m_box['height'] - 1, (m_box, b_box)
                    expect(bar).to_have_attribute('data-state', 'done', timeout=15000)
                    expect(bar.locator('.autosave-upload-timer')).to_contain_text('s')
                    expect(bar).to_be_hidden(timeout=6000)

                    # 7d. Bug 1: Sector in auto_save mode keeps #autoSaveUploadBar hidden until #btnSectorSave
                    page.locator('#btnPdfCreateSector').click()
                    page.locator('#sectorName').fill('Zona APK')
                    page.locator('#sectorShape').select_option('rectangle')
                    page.locator('#btnStartSectorDrawing').click()
                    expect(page.locator('#btnSectorSave')).to_be_visible()
                    expect(bar).to_be_hidden()
                    page.locator('#sectorEditShape').select_option('circle')
                    page.evaluate("""() => {
                        const c = document.getElementById('sectorEditColor');
                        c.value = '#3b82f6';
                        c.dispatchEvent(new Event('change', { bubbles: true }));
                    }""")
                    page.wait_for_timeout(150)
                    expect(bar).to_be_hidden()
                    page.locator('#btnSectorSave').click()
                    expect(bar).to_be_visible(timeout=5000)
                    expect(bar).to_have_attribute('data-state', 'done', timeout=15000)
                    expect(bar).to_be_hidden(timeout=6000)

                    # 7e. Bug 2: Move mode exits on double-click outside (normal & fullscreen), keeping button selected
                    page.locator('#pdfViewport').scroll_into_view_if_needed()
                    page.locator('#btnPdfMoveMarker').click()
                    page.wait_for_function('projectWorkspace.active.viewer.moving === true')
                    expect(page.locator('#btnPdfMoveMarker')).to_have_attribute('aria-pressed', 'true')
                    marker_loc = page.locator(f'#pdfViewport .pdf-plan-marker[data-pdf-marker-id="{live_marker_id}"]')
                    m_box = marker_loc.bounding_box()
                    page.mouse.move(m_box['x'] + m_box['width'] / 2, m_box['y'] + m_box['height'] / 2)
                    page.mouse.down()
                    page.mouse.move(m_box['x'] + m_box['width'] / 2 + 24, m_box['y'] + m_box['height'] / 2 + 12, steps=4)
                    page.mouse.up()
                    page.wait_for_function('!projectWorkspace.active.isBusy()')
                    marker_loc.click()
                    assert page.evaluate('!window.workbookEditor?.visible && !document.getElementById("buttonDetailsModal")?.classList.contains("show")')
                    page.wait_for_function('projectWorkspace.active.viewer.moving === true')
                    empty_box = page.locator('#pdfViewport .pdf-plan-page').bounding_box()
                    page.mouse.dblclick(empty_box['x'] + empty_box['width'] * 0.85, empty_box['y'] + empty_box['height'] * 0.2)
                    page.wait_for_function('projectWorkspace.active.viewer.moving === false')
                    expect(page.locator('#btnPdfMoveMarker')).to_have_attribute('aria-pressed', 'false')
                    assert page.evaluate(f'projectWorkspace.selected?.buttonId === {live_marker_id}')

                    marker_loc.click()
                    page.wait_for_function('window.workbookEditor?.visible === true || document.getElementById("buttonDetailsModal")?.classList.contains("show")', timeout=10000)
                    if page.evaluate('Boolean(window.workbookEditor?.visible)'):
                        page.wait_for_function('!window.workbookEditor.busy')
                        page.locator('#workbookEditorClose').click()
                    else:
                        page.locator('#buttonDetailsModal .btn-close').click()
                    page.wait_for_function('!window.workbookEditor?.visible && !document.getElementById("buttonDetailsModal")?.classList.contains("show")')

                    page.locator('#btnPdfFullscreen').click()
                    page.wait_for_function('projectWorkspace.full === true')
                    expect(page.locator('[data-signal-meter].is-fullscreen')).to_be_visible()
                    page.locator('#fullscreenMoveMarkerQuick').click()
                    page.wait_for_function('projectWorkspace.active.viewer.moving === true')
                    full_empty = page.locator('#pdfViewport .pdf-plan-page').bounding_box()
                    page.mouse.dblclick(full_empty['x'] + full_empty['width'] * 0.85, full_empty['y'] + full_empty['height'] * 0.2)
                    page.wait_for_function('projectWorkspace.active.viewer.moving === false')
                    expect(page.locator('#fullscreenMoveMarkerQuick')).to_have_attribute('aria-pressed', 'false')
                    page.locator('#btnExitPlanFullscreen').click()

                    assert not errors, f'Browser page errors: {errors}'
                    browser.close()
        finally:
            engine.config['automaticSync'] = False
            server.shutdown()
            server.server_close()
            from django.db import connections
            connections.close_all()

        print('PASS: xls_autosave_and_ux_smoke (all backend, publication fast paths, signal meter, pre-stage, auto-save bar, sector bug 1, and move-exit bug 2 checks passed)')


if __name__ == '__main__':
    run()
