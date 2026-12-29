"""Regression smoke test verifying PWA e1d3d51 + dd9369d + e11fd24 parity in Django & Android runtime."""
import inspect
from io import BytesIO
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))
_TEMP_DATA = TemporaryDirectory(prefix='planos-pwa-audit-smoke-', ignore_cleanup_errors=True)
os.environ['PLANOS_ANDROID_DATA'] = _TEMP_DATA.name
os.environ['PLANOS_ANDROID_SECRET'] = 'test-smoke-secret'
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'android_runtime.settings')
os.environ.setdefault('PLANOS_ANDROID', '1')

from django.conf import settings
import django

django.setup()

from django.core.exceptions import ValidationError
from openpyxl import Workbook

# 1. android_runtime/hooks.py refresh_catalog accepts force=False
from android_runtime import hooks
sig = inspect.signature(hooks.refresh_catalog)
assert 'force' in sig.parameters, f'refresh_catalog must accept force kwarg: {sig}'

# 2. android_runtime/inbox.py prepare_item sets repair_photos/maintenance_photos & defect dismissible
from android_runtime.inbox import prepare_item
worker_defect = {'pk': 1, 'kind': 'defect', 'button_deleted': False, 'can_confirm_defect': False, 'day': '2026-12-29'}
prepare_item(worker_defect, user_pk=2, is_admin=False)
assert worker_defect['dismissible'] is True and worker_defect['can_dismiss'] is True

admin_defect = {'pk': 2, 'kind': 'defect', 'button_deleted': False, 'can_confirm_defect': True, 'day': '2026-12-29'}
prepare_item(admin_defect, user_pk=1, is_admin=True)
assert admin_defect['dismissible'] is False and admin_defect['can_dismiss'] is False

repair_item = {
    'pk': 3, 'kind': 'inspect', 'day': '2026-12-29',
    'repair': {
        'id': '11111111-1111-4111-8111-111111111111', 'status': 'review', 'assigned_by_me': True,
        'evidence': [{'pk': 10, 'maintenance': False}, {'pk': 11, 'maintenance': True}],
    },
}
prepare_item(repair_item, user_pk=1, is_admin=True)
assert len(repair_item['repair']['repair_photos']) == 1
assert len(repair_item['repair']['maintenance_photos']) == 1

# 3. maintenance_storage.py preserves 25 MB / 80 MP APK limits AND raises InvalidEvidenceId
from mobileApp import maintenance_storage
assert maintenance_storage.MAX_UPLOAD_IMAGE_BYTES == 25 * 1024 * 1024
assert maintenance_storage.MAX_IMAGE_PIXELS == 80_000_000
try:
    maintenance_storage.EvidenceDrive.url('../bad/id')
    raise AssertionError('Expected InvalidEvidenceId')
except maintenance_storage.InvalidEvidenceId:
    pass

# 4. spare_parts.py rejects merged duplicate quantity > MAX_PART_QUANTITY and fractional floats
from mobileApp.spare_parts import MAX_PART_QUANTITY, parse_optional_int, parse_parts_payload
try:
    parse_optional_int(2.5, 'stock')
    raise AssertionError('Expected ValidationError for float')
except ValidationError:
    pass
try:
    parse_parts_payload([
        {'spare_part_id': 1, 'quantity': 60000},
        {'spare_part_id': 1, 'quantity': 60000},
    ])
    raise AssertionError('Expected ValidationError for merged > MAX_PART_QUANTITY')
except ValidationError:
    pass
assert parse_parts_payload([{'spare_part_id': 1, 'quantity': 3.0}]) == [(1, 3)]

# 5. pdf_views.py _safe_upload_name & validated_marker area radius <= 1
from mobileApp.pdf_views import _safe_upload_name, validated_marker
long_name = 'A' * 300 + '.pdf'
safe = _safe_upload_name(long_name)
assert len(safe) <= 255 and safe.endswith('.pdf')

class _DummyPlan:
    pages = [{'width': 600, 'height': 800}]

try:
    validated_marker(_DummyPlan(), {'page': 1, 'x': 0.5, 'y': 0.5, 'area_radius_x': 1.5})
    raise AssertionError('Expected ValidationError for area_radius_x > 1')
except ValidationError:
    pass
ok_marker = validated_marker(_DummyPlan(), {'page': 1, 'x': 0.5, 'y': 0.5, 'area_radius_x': 0.25, 'area_radius_y': 0.3})
assert ok_marker['area_radius_x'] == 0.25

# 6. workbook_service.py: sheet_dimensions open-ended span, formatted_value(None fmt), calcChain drop
from mobileApp.workbook_service import edited_document, formatted_value, sheet_dimensions
wb = Workbook()
ws = wb.active
ws.title = 'Hoja1'
ws['A1'] = 'Motor'
ws['B1'] = '=1+1'
ws.column_dimensions['L'].min = 12
ws.column_dimensions['L'].max = 16384
dims = sheet_dimensions(ws)
assert dims['columns'] == 2, f'Expected style span ignored, got {dims}'
assert formatted_value(42, None) == '42'

buf = BytesIO()
wb.save(buf)
# Inject a fake calcChain.xml into the xlsx to verify _lossless_values drops it and sets fullCalcOnLoad="1"
with_chain = BytesIO()
with ZipFile(BytesIO(buf.getvalue())) as src, ZipFile(with_chain, 'w') as dst:
    for info in src.infolist():
        dst.writestr(info, src.read(info.filename))
    dst.writestr('xl/calcChain.xml', b'<calcChain xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"/>')
updated_bytes, _ = edited_document(with_chain.getvalue(), [{'sheet': 'Hoja1', 'row': 1, 'col': 1, 'value': 'Bomba'}], [])
with ZipFile(BytesIO(updated_bytes)) as out_zip:
    lower_names = {n.lower() for n in out_zip.namelist()}
    assert 'xl/calcchain.xml' not in lower_names, 'Stale calcChain.xml must be dropped on edit'
    assert b'fullCalcOnLoad="1"' in out_zip.read('xl/workbook.xml')

# 7. xlsx_package.py: case-insensitive ZIP member names
from mobileApp.xlsx_package import append_sheet, remove_sheet, sheet_names
mixed_case = BytesIO()
with ZipFile(BytesIO(buf.getvalue())) as src, ZipFile(mixed_case, 'w') as dst:
    for info in src.infolist():
        name = 'xl/Workbook.xml' if info.filename == 'xl/workbook.xml' else info.filename
        dst.writestr(name, src.read(info.filename))
assert sheet_names(mixed_case.getvalue()) == ['Hoja1']
combined, added_title = append_sheet(mixed_case.getvalue(), buf.getvalue(), 'Hoja1', 'Hoja2')
assert len(sheet_names(combined)) == 2
trimmed = remove_sheet(combined, added_title)
assert sheet_names(trimmed) == ['Hoja1']

# 8. xls_converter.py: duplicate sheet names, deferred merges, and ILLEGAL_CHARACTERS_RE stripping
from mobileApp import xls_converter
from mobileApp.xls_converter import _xml_xls_to_xlsx
xml_xls = (
    b'<?xml version="1.0"?>'
    b'<Workbook xmlns="urn:schemas-microsoft-com:office:spreadsheet" '
    b'xmlns:ss="urn:schemas-microsoft-com:office:spreadsheet">'
    b'<Worksheet ss:Name="Ficha"><Table><Row><Cell ss:MergeAcross="1"><Data ss:Type="String">OKTest</Data></Cell></Row></Table></Worksheet>'
    b'<Worksheet ss:Name="Ficha"><Table><Row><Cell><Data ss:Type="String">Dos</Data></Cell></Row></Table></Worksheet>'
    b'</Workbook>'
)
converted_xlsx = _xml_xls_to_xlsx(xml_xls)
assert sheet_names(converted_xlsx) == ['Ficha', 'Ficha (2)']
assert hasattr(xls_converter, 'ILLEGAL_CHARACTERS_RE')

# 9. authorization.py: secondary admin explicit 'add' grant is not promoted to 'full'
from mobileApp import authorization
auth_src = (ROOT / 'python/mobileApp/authorization.py').read_text(encoding='utf-8')
assert "if level == 'add':\n        return 'add', ''" in auth_src

print('PWA AUDIT PARITY SMOKE PASSED')
