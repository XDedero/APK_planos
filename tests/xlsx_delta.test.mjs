import test from 'node:test';
import assert from 'node:assert/strict';
import { webcrypto } from 'node:crypto';

import {
  parseZip,
  buildZip,
  buildDeltaWorkbook,
  computeWorkbookSheetHashes,
  computeSheetDelta,
} from '../supabase-api/functions/mobile-api/xlsx_delta.mjs';
import { createProjects } from '../supabase-api/functions/mobile-api/projects.mjs';

globalThis.crypto ??= webcrypto;

const encoder = new TextEncoder();

function makeMinimalXlsx(sheets, sharedStrings = [], stylesXml = null) {
  const entries = [
    {
      name: '[Content_Types].xml',
      data: encoder.encode(
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">' +
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>' +
        '<Default Extension="xml" ContentType="application/xml"/>' +
        '<Default Extension="png" ContentType="image/png"/>' +
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>' +
        sheets.map((_, idx) => `<Override PartName="/xl/worksheets/sheet${idx + 1}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>`).join('') +
        (sharedStrings.length ? '<Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>' : '') +
        (stylesXml ? '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>' : '') +
        '</Types>'
      ),
    },
    {
      name: '_rels/.rels',
      data: encoder.encode(
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' +
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>' +
        '</Relationships>'
      ),
    },
    {
      name: 'xl/workbook.xml',
      data: encoder.encode(
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">' +
        '<sheets>' +
        sheets.map((s, idx) => `<sheet name="${s.name}" sheetId="${idx + 1}" r:id="rId${idx + 1}"/>`).join('') +
        '</sheets></workbook>'
      ),
    },
    {
      name: 'xl/_rels/workbook.xml.rels',
      data: encoder.encode(
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' +
        sheets.map((_, idx) => `<Relationship Id="rId${idx + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet${idx + 1}.xml"/>`).join('') +
        (sharedStrings.length ? `<Relationship Id="rId${sheets.length + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/>` : '') +
        (stylesXml ? `<Relationship Id="rId${sheets.length + 2}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>` : '') +
        '</Relationships>'
      ),
    },
  ];
  if (sharedStrings.length) {
    entries.push({
      name: 'xl/sharedStrings.xml',
      data: encoder.encode(
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
        `<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="${sharedStrings.length}" uniqueCount="${sharedStrings.length}">` +
        sharedStrings.map(s => `<si><t>${s}</t></si>`).join('') +
        '</sst>'
      ),
    });
  }
  if (stylesXml) {
    entries.push({ name: 'xl/styles.xml', data: encoder.encode(stylesXml) });
  }
  for (let i = 0; i < sheets.length; i += 1) {
    entries.push({
      name: `xl/worksheets/sheet${i + 1}.xml`,
      data: encoder.encode(sheets[i].xml),
    });
    for (const extra of (sheets[i].extras || [])) entries.push(extra);
  }
  return buildZip(entries);
}

test('xlsx_delta keeps untouched sheet hashes stable when sibling sheets, sharedStrings, or styles change', async () => {
  const stylesV1 =
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
    '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">' +
    '<fonts count="2"><font><sz val="11"/></font><font><sz val="14"/></font></fonts>' +
    '<fills count="1"><fill><patternFill patternType="none"/></fill></fills>' +
    '<borders count="2"><border/><border><left style="thin"/></border></borders>' +
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>' +
    '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/><xf numFmtId="0" fontId="1" fillId="0" borderId="1" xfId="0"/></cellXfs>' +
    '</styleSheet>';

  const stylesV2 =
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
    '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">' +
    '<fonts count="3"><font><sz val="11"/></font><font><sz val="14"/></font><font><b/><sz val="16"/></font></fonts>' +
    '<fills count="1"><fill><patternFill patternType="none"/></fill></fills>' +
    '<borders count="2"><border/><border><left style="thin"/></border></borders>' +
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>' +
    '<cellXfs count="3"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/><xf numFmtId="0" fontId="1" fillId="0" borderId="1" xfId="0"/><xf numFmtId="0" fontId="2" fillId="0" borderId="1" xfId="0"/></cellXfs>' +
    '</styleSheet>';

  const sheet1Xml =
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
    '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">' +
    '<sheetData><row r="1"><c r="A1" t="s" s="1"><v>0</v></c><c r="B1"><f>2+2</f><v>4</v></c></row></sheetData>' +
    '</worksheet>';
  const sheet2V1Xml =
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
    '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">' +
    '<sheetData><row r="1"><c r="A1" t="s"><v>1</v></c></row></sheetData>' +
    '</worksheet>';
  const sheet2V2Xml =
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
    '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">' +
    '<sheetData><row r="1"><c r="A1" t="s" s="2"><v>2</v></c></row></sheetData>' +
    '</worksheet>';
  const sheet3Xml =
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
    '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">' +
    '<sheetData><row r="1"><c r="A1"><v>99</v></c></row></sheetData>' +
    '</worksheet>';
  const sheet4Xml =
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
    '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">' +
    '<sheetData><row r="1"><c r="A1" t="s" s="2"><v>3</v></c></row></sheetData>' +
    '</worksheet>';

  const v1Bytes = await makeMinimalXlsx(
    [{ name: 'Motor 1', xml: sheet1Xml }, { name: 'Motor 2', xml: sheet2V1Xml }, { name: 'Listado', xml: sheet3Xml }],
    ['Motor Uno', 'Motor Dos', 'Motor Dos Editado'],
    stylesV1,
  );
  // Simulate adding a new sheet + adding new style + editing only Motor 2 (sharedString index in Sheet 1 unchanged)
  const v2Bytes = await makeMinimalXlsx(
    [{ name: 'Motor 1', xml: sheet1Xml }, { name: 'Motor 2', xml: sheet2V2Xml }, { name: 'Listado', xml: sheet3Xml }, { name: 'Motor 4', xml: sheet4Xml }],
    ['Motor Uno', 'Motor Dos', 'Motor Dos Editado', 'Motor Cuatro'],
    stylesV2,
  );

  const v1Info = await computeWorkbookSheetHashes(parseZip(v1Bytes));
  const v2Info = await computeWorkbookSheetHashes(parseZip(v2Bytes));
  assert.equal(v1Info.hashes['Motor 1'], v2Info.hashes['Motor 1']);
  assert.equal(v1Info.hashes['Listado'], v2Info.hashes['Listado']);
  assert.notEqual(v1Info.hashes['Motor 2'], v2Info.hashes['Motor 2']);

  const delta = await computeSheetDelta(v2Bytes, v1Info.hashes);
  assert.equal(delta.mode, 'delta');
  assert.equal(delta.full_required, false);
  assert.deepEqual(delta.changed_sheets, ['Motor 2', 'Motor 4']);
  assert.deepEqual(delta.deleted_sheets, []);
  assert.ok(delta.deltaBytes instanceof Uint8Array && delta.deltaBytes.byteLength > 0);

  const deltaZip = parseZip(delta.deltaBytes);
  const deltaInfo = await computeWorkbookSheetHashes(deltaZip);
  assert.deepEqual(deltaInfo.order, ['Motor 2', 'Motor 4']);
  assert.ok(!deltaZip.entries.has('xl/worksheets/sheet3.xml'));

  // Zero-change call returns metadata mode with no delta bytes
  const noop = await computeSheetDelta(v2Bytes, v2Info.hashes);
  assert.equal(noop.mode, 'metadata');
  assert.equal(noop.full_required, false);
  assert.equal(noop.deltaBytes, null);

  // Missing clientHashes or >=65% changed sheets triggers full fallback
  const noBase = await computeSheetDelta(v2Bytes, {});
  assert.equal(noBase.mode, 'full');
  assert.equal(noBase.full_required, true);

  const mostlyChanged = await computeSheetDelta(v2Bytes, { 'Motor 1': 'bad', 'Motor 2': 'bad', 'Listado': 'bad', 'Motor 4': v2Info.hashes['Motor 4'] });
  assert.equal(mostlyChanged.mode, 'full');
  assert.equal(mostlyChanged.full_required, true);
});

test('xlsx_delta includes only drawing/media parts referenced by changed sheets', async () => {
  const relNs = 'http://schemas.openxmlformats.org/package/2006/relationships';
  const extras1 = [
    { name: 'xl/worksheets/_rels/sheet1.xml.rels', data: encoder.encode(`<Relationships xmlns="${relNs}"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/drawing" Target="../drawings/drawing1.xml"/></Relationships>`) },
    { name: 'xl/drawings/drawing1.xml', data: encoder.encode('<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"/>') },
    { name: 'xl/drawings/_rels/drawing1.xml.rels', data: encoder.encode(`<Relationships xmlns="${relNs}"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="../media/image1.png"/></Relationships>`) },
    { name: 'xl/media/image1.png', data: new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10]) },
  ];
  const extras2 = [
    { name: 'xl/worksheets/_rels/sheet2.xml.rels', data: encoder.encode(`<Relationships xmlns="${relNs}"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/drawing" Target="../drawings/drawing2.xml"/></Relationships>`) },
    { name: 'xl/drawings/drawing2.xml', data: encoder.encode('<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"/>') },
    { name: 'xl/drawings/_rels/drawing2.xml.rels', data: encoder.encode(`<Relationships xmlns="${relNs}"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="../media/image2.png"/></Relationships>`) },
    { name: 'xl/media/image2.png', data: new Uint8Array([1, 2, 3, 4, 5, 6, 7, 8]) },
  ];
  const drawingSheet1 = '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheetData><row r="1"><c r="A1"><v>1</v></c></row></sheetData><drawing r:id="rId1"/></worksheet>';
  const drawingSheet2 = '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheetData><row r="1"><c r="A1"><v>2</v></c></row></sheetData><drawing r:id="rId1"/></worksheet>';
  const blankSheet = '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1"><v>3</v></c></row></sheetData></worksheet>';

  const full = await makeMinimalXlsx([
    { name: 'HojaImg1', xml: drawingSheet1, extras: extras1 },
    { name: 'HojaImg2', xml: drawingSheet2, extras: extras2 },
    { name: 'Hoja3', xml: blankSheet },
  ]);
  const { deltaBytes } = await buildDeltaWorkbook(parseZip(full), ['HojaImg2']);
  const deltaZip = parseZip(deltaBytes);
  assert.ok(deltaZip.entries.has('xl/media/image2.png'));
  assert.ok(deltaZip.entries.has('xl/drawings/drawing2.xml'));
  assert.ok(!deltaZip.entries.has('xl/media/image1.png'));
  assert.ok(!deltaZip.entries.has('xl/drawings/drawing1.xml'));
});

test('createProjects exposes binary md5/size, supports_sheet_delta, and binary_revision', async () => {
  const row = {
    drive_file_id: 'p-1',
    name: 'Plano.pdf',
    association_key: 'pk-1',
    imported_at: '2026-12-10T10:00:00Z',
    excel_id: 'wb-drv',
    excel_name: 'Plano.xlsx',
    excel_date: '2026-12-10T11:00:00Z',
    size_bytes: 12345,
    mirror_meta_hash: 'meta_3',
  };
  const q = async (sql) => {
    if (sql.includes('FROM "public"."pdf_plans" p')) return [row];
    if (sql.includes('FROM app_mobile.projects')) {
      return [{ project_key: 'pk-1', owner_username: 'owner', app_revision: '7', metadata_revision: 3, auto_save: true }];
    }
    if (sql.includes('mobileApp_pdfplan')) {
      return [{ id: 1, plan_id: 1, cloud_origin: 'p-1', cloud_key: 'pk-1', owner_username: 'owner', username: 'owner', auto_save: true, tenant_meta_hash: 'meta_3' }];
    }
    if (sql.includes('mobileApp_liveplanstate')) return [{ revision: 1 }];
    if (sql.includes('auth_user')) return [{ username: 'owner', first_name: 'Owner', last_name: '' }];
    return [];
  };
  const api = createProjects({
    q,
    table: (s, t) => `"${s}"."${t}"`,
    tenant: () => 'tenant_a',
    mirror: () => 'public',
    requireValue: (cond, msg, status = 400) => {
      if (!cond) {
        const err = new Error(msg);
        err.status = status;
        throw err;
      }
    },
    getPublications: () => ({
      metadata: async (_user, id) => id === 'p-1'
        ? { id: 'p-1', trashed: false, md5Checksum: 'aa11', size: 12345, appProperties: { associationKey: 'pk-1' } }
        : { id: 'wb-drv', trashed: false, md5Checksum: 'bb22', size: 6789, appProperties: { associationKey: 'pk-1' } },
      pairRevision: async () => 'rev:pk-1',
    }),
    getRepairs: () => ({
      projectState: async () => ({ active_repairs: [], resolved_defects: [], latest_maintenances: [] }),
    }),
    userId: async () => 7,
  });

  const user = { company_id: 'c-1', username: 'owner', role: 'administrator', primary_administrator: true };
  const payload = await api.project(user, 'p-1');
  assert.equal(payload.source_md5, 'aa11');
  assert.equal(payload.source_size, 12345);
  assert.equal(payload.workbook_md5, 'bb22');
  assert.equal(payload.workbook_size, 6789);
  assert.equal(payload.supports_sheet_delta, true);

  const live = await api.liveState(user, 'p-1');
  assert.ok(live.binary_revision.startsWith('p-1:wb-drv:7:'));
  assert.ok(live.revision.endsWith(':meta_3'));
  assert.ok(!live.binary_revision.endsWith(':meta_3'));
  assert.ok(live.revision.startsWith('1:1:'));
});
