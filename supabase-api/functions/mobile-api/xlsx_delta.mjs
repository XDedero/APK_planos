/**
 * Zero-dependency OOXML (.xlsx) ZIP reader/writer, per-sheet semantic hashing,
 * and subset workbook delta builder compatible with Deno Edge & Node 18+.
 */

const textDecoder = new TextDecoder('utf-8');
const textEncoder = new TextEncoder();

const CRC_TABLE = (() => {
  const table = new Uint32Array(256);
  for (let i = 0; i < 256; i++) {
    let c = i;
    for (let k = 0; k < 8; k++) c = (c & 1) ? (0xedb88320 ^ (c >>> 1)) : (c >>> 1);
    table[i] = c >>> 0;
  }
  return table;
})();

export function crc32(bytes) {
  let crc = 0xffffffff;
  for (let i = 0; i < bytes.length; i++) crc = CRC_TABLE[(crc ^ bytes[i]) & 0xff] ^ (crc >>> 8);
  return (crc ^ 0xffffffff) >>> 0;
}

export function uint8ToBase64(bytes) {
  const arr = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
  let out = '';
  const step = 0x6000; // multiple of 3 so intermediate chunks have no '=' padding
  for (let i = 0; i < arr.length; i += step) {
    const slice = arr.subarray(i, Math.min(i + step, arr.length));
    let bin = '';
    for (let j = 0; j < slice.length; j++) bin += String.fromCharCode(slice[j]);
    out += btoa(bin);
  }
  return out;
}

export async function sha256Hex(parts) {
  const chunks = Array.isArray(parts) ? parts : [parts];
  let total = 0;
  const encoded = chunks.map(p => {
    const arr = typeof p === 'string' ? textEncoder.encode(p) : (p instanceof Uint8Array ? p : new Uint8Array(p));
    total += arr.length;
    return arr;
  });
  const combined = new Uint8Array(total);
  let at = 0;
  for (const arr of encoded) {
    combined.set(arr, at);
    at += arr.length;
  }
  const digest = await crypto.subtle.digest('SHA-256', combined);
  return Array.from(new Uint8Array(digest), b => b.toString(16).padStart(2, '0')).join('');
}

async function runStreamTransform(bytes, transform) {
  const stream = new Blob([bytes]).stream().pipeThrough(transform);
  const ab = await new Response(stream).arrayBuffer();
  return new Uint8Array(ab);
}

let nodeZlibPromise = null;
async function getNodeZlib() {
  if (!nodeZlibPromise) nodeZlibPromise = import('node:zlib');
  return nodeZlibPromise;
}

async function inflateRaw(bytes) {
  try {
    return await runStreamTransform(bytes, new DecompressionStream('deflate-raw'));
  } catch (err) {
    if (err?.code === 'ERR_INVALID_ARG_VALUE' || err instanceof TypeError || typeof DecompressionStream !== 'function') {
      const { inflateRawSync } = await getNodeZlib();
      return new Uint8Array(inflateRawSync(bytes));
    }
    throw err;
  }
}

async function deflateRaw(bytes) {
  try {
    return await runStreamTransform(bytes, new CompressionStream('deflate-raw'));
  } catch (err) {
    if (err?.code === 'ERR_INVALID_ARG_VALUE' || err instanceof TypeError || typeof CompressionStream !== 'function') {
      const { deflateRawSync } = await getNodeZlib();
      return new Uint8Array(deflateRawSync(bytes));
    }
    throw err;
  }
}

function readU16(view, offset) { return view.getUint16(offset, true); }
function readU32(view, offset) { return view.getUint32(offset, true); }
function writeU16(view, offset, v) { view.setUint16(offset, v & 0xffff, true); }
function writeU32(view, offset, v) { view.setUint32(offset, v >>> 0, true); }

export function parseZip(buffer) {
  const bytes = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  if (bytes.length < 22) throw new Error('Invalid ZIP: file too short');

  let eocdOffset = -1;
  const minOffset = Math.max(0, bytes.length - 65558);
  for (let i = bytes.length - 22; i >= minOffset; i--) {
    if (bytes[i] === 0x50 && bytes[i + 1] === 0x4b && bytes[i + 2] === 0x05 && bytes[i + 3] === 0x06) {
      const commentLen = readU16(view, i + 20);
      if (i + 22 + commentLen <= bytes.length) {
        eocdOffset = i;
        break;
      }
    }
  }
  if (eocdOffset < 0) throw new Error('Invalid ZIP: missing central directory end');

  const totalEntries = readU16(view, eocdOffset + 10);
  const cdSize = readU32(view, eocdOffset + 12);
  const cdOffset = readU32(view, eocdOffset + 16);
  if (totalEntries === 0xffff || cdOffset === 0xffffffff || cdOffset + cdSize > eocdOffset) {
    throw new Error('Unsupported or corrupted ZIP central directory');
  }

  const entries = new Map();
  const byLower = new Map();
  const order = [];
  let cursor = cdOffset;

  for (let idx = 0; idx < totalEntries; idx++) {
    if (cursor + 46 > bytes.length || readU32(view, cursor) !== 0x02014b50) {
      throw new Error('Corrupted ZIP central directory entry');
    }
    const flags = readU16(view, cursor + 8);
    const method = readU16(view, cursor + 10);
    const crc = readU32(view, cursor + 16);
    const compSize = readU32(view, cursor + 20);
    const uncompSize = readU32(view, cursor + 24);
    const nameLen = readU16(view, cursor + 28);
    const extraLen = readU16(view, cursor + 30);
    const commentLen = readU16(view, cursor + 32);
    const localOffset = readU32(view, cursor + 42);
    const nameBytes = bytes.subarray(cursor + 46, cursor + 46 + nameLen);
    const name = textDecoder.decode(nameBytes);
    cursor += 46 + nameLen + extraLen + commentLen;

    if (localOffset + 30 > bytes.length || readU32(view, localOffset) !== 0x04034b50) {
      throw new Error('Corrupted ZIP local header');
    }
    const localNameLen = readU16(view, localOffset + 26);
    const localExtraLen = readU16(view, localOffset + 28);
    const dataStart = localOffset + 30 + localNameLen + localExtraLen;
    if (dataStart + compSize > bytes.length) {
      throw new Error('Corrupted ZIP entry bounds');
    }
    const compressed = bytes.subarray(dataStart, dataStart + compSize);
    const entry = { name, flags, method, crc, compSize, uncompSize, compressed, cached: null };
    entries.set(name, entry);
    byLower.set(name.toLowerCase(), entry);
    order.push(name);
  }

  async function readBytes(name) {
    const entry = entries.get(name) || byLower.get(String(name).toLowerCase());
    if (!entry) return null;
    if (entry.cached) return entry.cached;
    let data;
    if (entry.method === 0) data = entry.compressed;
    else if (entry.method === 8) data = await inflateRaw(entry.compressed);
    else throw new Error(`Unsupported ZIP compression method ${entry.method}`);
    if (data.length !== entry.uncompSize || (entry.crc && crc32(data) !== entry.crc)) {
      throw new Error(`ZIP integrity check failed for ${entry.name}`);
    }
    entry.cached = data;
    return data;
  }

  async function readText(name) {
    const data = await readBytes(name);
    return data ? textDecoder.decode(data) : null;
  }

  return { size: bytes.length, entries, byLower, order, readBytes, readText };
}

const PRECOMPRESSED_RE = /\.(png|jpe?g|gif|webp|zip|emf|wmf)$/i;

export async function buildZip(items) {
  const prepared = [];
  let localTotal = 0;
  let cdTotal = 0;
  // Standard fixed DOS timestamp (2000-01-01 00:00:00) matching xlsx_package/attach_manifest.
  const dosTime = 0x0000;
  const dosDate = 0x2821;

  for (const item of items) {
    const name = item.name;
    const raw = item.data instanceof Uint8Array ? item.data : textEncoder.encode(String(item.data));
    const nameBytes = textEncoder.encode(name);
    const compress = item.method !== 0 && raw.length > 64 && !PRECOMPRESSED_RE.test(name);
    const crc = crc32(raw);
    const method = compress ? 8 : 0;
    const payload = compress ? await deflateRaw(raw) : raw;
    prepared.push({ nameBytes, raw, payload, method, crc });
    localTotal += 30 + nameBytes.length + payload.length;
    cdTotal += 46 + nameBytes.length;
  }

  const out = new Uint8Array(localTotal + cdTotal + 22);
  const view = new DataView(out.buffer);
  let offset = 0;
  const offsets = [];

  for (const item of prepared) {
    offsets.push(offset);
    writeU32(view, offset, 0x04034b50);
    writeU16(view, offset + 4, 20);
    writeU16(view, offset + 6, 0x0800);
    writeU16(view, offset + 8, item.method);
    writeU16(view, offset + 10, dosTime);
    writeU16(view, offset + 12, dosDate);
    writeU32(view, offset + 14, item.crc);
    writeU32(view, offset + 18, item.payload.length);
    writeU32(view, offset + 22, item.raw.length);
    writeU16(view, offset + 26, item.nameBytes.length);
    writeU16(view, offset + 28, 0);
    out.set(item.nameBytes, offset + 30);
    out.set(item.payload, offset + 30 + item.nameBytes.length);
    offset += 30 + item.nameBytes.length + item.payload.length;
  }

  const cdStart = offset;
  for (let i = 0; i < prepared.length; i++) {
    const item = prepared[i];
    writeU32(view, offset, 0x02014b50);
    writeU16(view, offset + 4, 20);
    writeU16(view, offset + 6, 20);
    writeU16(view, offset + 8, 0x0800);
    writeU16(view, offset + 10, item.method);
    writeU16(view, offset + 12, dosTime);
    writeU16(view, offset + 14, dosDate);
    writeU32(view, offset + 16, item.crc);
    writeU32(view, offset + 20, item.payload.length);
    writeU32(view, offset + 24, item.raw.length);
    writeU16(view, offset + 28, item.nameBytes.length);
    writeU16(view, offset + 30, 0);
    writeU16(view, offset + 32, 0);
    writeU16(view, offset + 34, 0);
    writeU16(view, offset + 36, 0);
    writeU32(view, offset + 38, 0);
    writeU32(view, offset + 42, offsets[i]);
    out.set(item.nameBytes, offset + 46);
    offset += 46 + item.nameBytes.length;
  }

  writeU32(view, offset, 0x06054b50);
  writeU16(view, offset + 4, 0);
  writeU16(view, offset + 6, 0);
  writeU16(view, offset + 8, prepared.length);
  writeU16(view, offset + 10, prepared.length);
  writeU32(view, offset + 12, cdTotal);
  writeU32(view, offset + 16, cdStart);
  writeU16(view, offset + 20, 0);
  return out;
}

function decodeXmlEntities(str) {
  return str.replace(/&(#x?[0-9a-fA-F]+|amp|lt|gt|quot|apos);/g, (_, entity) => {
    if (entity === 'amp') return '&';
    if (entity === 'lt') return '<';
    if (entity === 'gt') return '>';
    if (entity === 'quot') return '"';
    if (entity === 'apos') return "'";
    const code = entity.startsWith('#x') ? parseInt(entity.slice(2), 16) : parseInt(entity.slice(1), 10);
    return Number.isFinite(code) ? String.fromCodePoint(code) : `&${entity};`;
  });
}

function encodeXmlAttr(str) {
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function parseAttrs(tagText) {
  const attrs = Object.create(null);
  const re = /([\w.:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')/g;
  let m;
  while ((m = re.exec(tagText)) !== null) {
    const val = decodeXmlEntities(m[2] ?? m[3] ?? '');
    attrs[m[1]] = val;
    const colon = m[1].indexOf(':');
    if (colon >= 0) attrs[m[1].slice(colon + 1)] = val;
  }
  return attrs;
}

function findTagEnd(xml, start) {
  let quote = '';
  for (let i = start; i < xml.length; i++) {
    const ch = xml[i];
    if (quote) {
      if (ch === quote) quote = '';
    } else if (ch === '"' || ch === "'") {
      quote = ch;
    } else if (ch === '>') {
      return i;
    }
  }
  return -1;
}

function extractDirectChildren(containerXml, childLocalName = null) {
  const items = [];
  if (!containerXml) return items;
  let pos = 0;
  let i = -1;
  while (pos < containerXml.length) {
    const lt = containerXml.indexOf('<', pos);
    if (lt < 0) break;
    if (containerXml.startsWith('<?', lt)) {
      const end = containerXml.indexOf('?>', lt + 2);
      pos = end >= 0 ? end + 2 : containerXml.length;
      continue;
    }
    if (containerXml.startsWith('<!--', lt)) {
      const end = containerXml.indexOf('-->', lt + 4);
      pos = end >= 0 ? end + 3 : containerXml.length;
      continue;
    }
    if (containerXml.startsWith('<!', lt)) {
      const gt = findTagEnd(containerXml, lt + 2);
      pos = gt >= 0 ? gt + 1 : containerXml.length;
      continue;
    }
    const gt = findTagEnd(containerXml, lt + 1);
    if (gt < 0 || containerXml.slice(lt, gt + 1).endsWith('/>')) return items;
    i = gt + 1;
    break;
  }
  if (i <= 0) return items;
  let depth = 0;
  let captureStart = -1;
  let captureName = '';
  let captureHeader = '';

  while (i < containerXml.length) {
    const lt = containerXml.indexOf('<', i);
    if (lt < 0) break;
    if (containerXml.startsWith('<!--', lt)) {
      const end = containerXml.indexOf('-->', lt + 4);
      i = end >= 0 ? end + 3 : containerXml.length;
      continue;
    }
    if (containerXml.startsWith('<![CDATA[', lt)) {
      const end = containerXml.indexOf(']]>', lt + 9);
      i = end >= 0 ? end + 3 : containerXml.length;
      continue;
    }
    if (containerXml.startsWith('<?', lt)) {
      const end = containerXml.indexOf('?>', lt + 2);
      i = end >= 0 ? end + 2 : containerXml.length;
      continue;
    }
    const gt = findTagEnd(containerXml, lt + 1);
    if (gt < 0) break;

    const rawTag = containerXml.slice(lt, gt + 1);
    if (rawTag.startsWith('</')) {
      if (depth === 0) break;
      depth -= 1;
      if (depth === 0 && captureStart >= 0) {
        if (!childLocalName || captureName === childLocalName) {
          items.push({ name: captureName, xml: containerXml.slice(captureStart, gt + 1), attrs: parseAttrs(captureHeader) });
        }
        captureStart = -1;
      }
      i = gt + 1;
      continue;
    }

    const nameMatch = /^<\s*(?:[\w.-]+:)?([\w.-]+)/.exec(rawTag);
    const local = nameMatch ? nameMatch[1] : '';
    const selfClosing = rawTag.endsWith('/>');
    if (selfClosing) {
      if (depth === 0 && (!childLocalName || local === childLocalName)) {
        items.push({ name: local, xml: rawTag, attrs: parseAttrs(rawTag) });
      }
    } else {
      if (depth === 0) {
        captureStart = lt;
        captureName = local;
        captureHeader = rawTag;
      }
      depth += 1;
    }
    i = gt + 1;
  }
  return items;
}

function findElementSlice(xml, localName) {
  const openRe = new RegExp(`<((?:[\\w.-]+:)?${localName})(?=[\\s>/])`, 'g');
  const m = openRe.exec(xml);
  if (!m) return null;
  const start = m.index;
  const openEnd = findTagEnd(xml, start + 1);
  if (openEnd < 0) return null;
  if (xml.slice(start, openEnd + 1).endsWith('/>')) {
    return { start, end: openEnd + 1, prefix: m[1].includes(':') ? m[1].split(':')[0] + ':' : '', selfClosing: true, xml: xml.slice(start, openEnd + 1) };
  }
  let depth = 1;
  let i = openEnd + 1;
  while (i < xml.length && depth > 0) {
    const lt = xml.indexOf('<', i);
    if (lt < 0) break;
    if (xml.startsWith('<!--', lt)) {
      const end = xml.indexOf('-->', lt + 4);
      i = end >= 0 ? end + 3 : xml.length;
      continue;
    }
    if (xml.startsWith('<![CDATA[', lt)) {
      const end = xml.indexOf(']]>', lt + 9);
      i = end >= 0 ? end + 3 : xml.length;
      continue;
    }
    const gt = findTagEnd(xml, lt + 1);
    if (gt < 0) break;
    const raw = xml.slice(lt, gt + 1);
    if (raw.startsWith('</')) depth -= 1;
    else if (!raw.endsWith('/>') && !raw.startsWith('<?')) depth += 1;
    i = gt + 1;
  }
  if (depth !== 0) return null;
  return { start, end: i, prefix: m[1].includes(':') ? m[1].split(':')[0] + ':' : '', selfClosing: false, xml: xml.slice(start, i) };
}

function relsPathFor(part) {
  if (!part) return '_rels/.rels';
  const slash = part.lastIndexOf('/');
  const dir = slash >= 0 ? part.slice(0, slash) : '';
  const base = slash >= 0 ? part.slice(slash + 1) : part;
  return dir ? `${dir}/_rels/${base}.rels` : `_rels/${base}.rels`;
}

function posixNormalize(path) {
  const out = [];
  for (const seg of path.split('/')) {
    if (!seg || seg === '.') continue;
    if (seg === '..') out.pop();
    else out.push(seg);
  }
  return out.join('/');
}

function replaceElementBody(fullXml, slice, tagLocalName, innerXml) {
  const openEnd = slice.xml.indexOf('>') + 1;
  let header = slice.xml.slice(0, openEnd);
  if (header.endsWith('/>')) header = header.slice(0, -2) + '>';
  return `${fullXml.slice(0, slice.start)}${header}${innerXml}</${slice.prefix}${tagLocalName}>${fullXml.slice(slice.end)}`;
}

function resolveTarget(basePart, target, byLower) {
  const clean = String(target || '').replace(/\\/g, '/');
  const raw = clean.startsWith('/') ? clean.slice(1) : (() => {
    const slash = basePart.lastIndexOf('/');
    const dir = slash >= 0 ? basePart.slice(0, slash + 1) : '';
    return posixNormalize(dir + clean);
  })();
  return byLower.get(raw.toLowerCase())?.name || raw;
}

function parseRelsXml(relsXml, basePart, byLower) {
  const rels = [];
  if (!relsXml) return rels;
  const container = findElementSlice(relsXml, 'Relationships')?.xml || relsXml;
  for (const child of extractDirectChildren(container, 'Relationship')) {
    const { Id = '', Type = '', Target = '', TargetMode = '' } = child.attrs;
    rels.push({
      id: Id,
      type: Type,
      target: Target,
      targetMode: TargetMode,
      resolved: TargetMode === 'External' ? '' : resolveTarget(basePart, Target, byLower),
      xml: child.xml,
    });
  }
  return rels;
}

function parseWorkbookIndex(zip, workbookXml, wbRelsXml) {
  const wbPart = zip.byLower.get('xl/workbook.xml')?.name || 'xl/workbook.xml';
  const sheetsContainer = findElementSlice(workbookXml, 'sheets');
  const rawSheets = extractDirectChildren(sheetsContainer?.xml || '', 'sheet');
  const rels = parseRelsXml(wbRelsXml, wbPart, zip.byLower);
  const relById = new Map(rels.map(r => [r.id, r]));

  const sheets = rawSheets.map((item, index) => {
    const rId = item.attrs.id || '';
    const rel = relById.get(rId);
    return {
      index,
      name: item.attrs.name || '',
      sheetId: item.attrs.sheetId || String(index + 1),
      state: item.attrs.state || 'visible',
      rId,
      part: rel?.resolved || '',
      xml: item.xml,
    };
  });
  return { wbPart, sheets, rels, relById };
}

export async function computeWorkbookSheetHashes(bufferOrZip) {
  const zip = bufferOrZip?.entries ? bufferOrZip : parseZip(bufferOrZip);
  const wbXml = await zip.readText('xl/workbook.xml');
  const wbRelsXml = await zip.readText('xl/_rels/workbook.xml.rels');
  if (!wbXml || !wbRelsXml) throw new Error('Invalid XLSX: missing workbook metadata');

  const { sheets } = parseWorkbookIndex(zip, wbXml, wbRelsXml);
  const stylesXml = (await zip.readText('xl/styles.xml')) || '';
  const themeXml = (await zip.readText('xl/theme/theme1.xml')) || '';
  const stringsXml = (await zip.readText('xl/sharedStrings.xml')) || '';

  const themeHash = themeXml ? await sha256Hex(themeXml) : '';
  const groupItems = (groupName, childName) => {
    const slice = findElementSlice(stylesXml, groupName);
    return slice ? extractDirectChildren(slice.xml, childName).map(c => c) : [];
  };
  const numFmtsMap = new Map();
  for (const nf of groupItems('numFmts', 'numFmt')) {
    if (nf.attrs.numFmtId) numFmtsMap.set(nf.attrs.numFmtId, nf.xml);
  }
  const fonts = groupItems('fonts', 'font');
  const fills = groupItems('fills', 'fill');
  const borders = groupItems('borders', 'border');
  const cellStyleXfs = groupItems('cellStyleXfs', 'xf');
  const cellXfs = groupItems('cellXfs', 'xf');
  const dxfs = groupItems('dxfs', 'dxf');
  const sstSlice = stringsXml ? findElementSlice(stringsXml, 'sst') : null;
  const sharedStrings = sstSlice ? extractDirectChildren(sstSlice.xml, 'si').map(c => c.xml) : [];

  const partHashMemo = new Map();
  async function hashPartGraph(part, seen) {
    if (!part || seen.has(part)) return '';
    seen.add(part);
    const data = await zip.readBytes(part);
    if (!data) return '';
    const relPath = zip.byLower.get(relsPathFor(part).toLowerCase())?.name;
    let contentHash = partHashMemo.get(part);
    if (!contentHash) {
      contentHash = await sha256Hex(data);
      partHashMemo.set(part, contentHash);
    }
    if (!relPath) return contentHash;
    const relsText = await zip.readText(relPath);
    const rels = parseRelsXml(relsText, part, zip.byLower);
    const childHashes = [];
    for (const rel of rels) {
      if (rel.targetMode === 'External') {
        childHashes.push(`ext:${rel.type}:${rel.target}`);
      } else if (rel.resolved && zip.byLower.has(rel.resolved.toLowerCase())) {
        const sub = await hashPartGraph(rel.resolved, seen);
        childHashes.push(`${rel.type}:${sub}`);
      }
    }
    return sha256Hex([contentHash, '|', ...childHashes]);
  }

  const hashes = Object.create(null);
  const order = [];

  for (const sheet of sheets) {
    order.push(sheet.name);
    if (!sheet.part) {
      hashes[sheet.name] = await sha256Hex(`missing:${sheet.name}`);
      continue;
    }
    const graphHash = await hashPartGraph(sheet.part, new Set());
    const sheetXml = (await zip.readText(sheet.part)) || '';

    const usedXfs = new Set();
    const usedDxfs = new Set();
    const usedStringIdx = new Set();

    const cellAttrRe = /<(?:[\w.-]+:)?(?:c|row|col)\b([^>]*)>/g;
    let cm;
    while ((cm = cellAttrRe.exec(sheetXml)) !== null) {
      const attrs = parseAttrs(cm[1]);
      const styleRaw = attrs.s ?? attrs.style;
      if (styleRaw != null && /^\d+$/.test(styleRaw)) usedXfs.add(Number(styleRaw));
      if (attrs.dxfId != null && /^\d+$/.test(attrs.dxfId)) usedDxfs.add(Number(attrs.dxfId));
    }
    const cellBlockRe = /<(?:[\w.-]+:)?c\b([^>]*[^/])>([\s\S]*?)<\/(?:[\w.-]+:)?c>/g;
    while ((cm = cellBlockRe.exec(sheetXml)) !== null) {
      const attrs = parseAttrs(cm[1]);
      if (attrs.t === 's') {
        const vMatch = /<(?:[\w.-]+:)?v[^>]*>(\d+)<\/(?:[\w.-]+:)?v>/.exec(cm[2]);
        if (vMatch) usedStringIdx.add(Number(vMatch[1]));
      }
    }
    const dxfAnyRe = /\bdxfId\s*=\s*(?:"(\d+)"|'([0-9]+)')/g;
    while ((cm = dxfAnyRe.exec(sheetXml)) !== null) {
      usedDxfs.add(Number(cm[1] ?? cm[2]));
    }

    const parts = [sheet.state, '|', themeHash, '|', graphHash];
    for (const idx of [...usedXfs].sort((a, b) => a - b)) {
      const xf = cellXfs[idx];
      if (!xf) continue;
      parts.push('|xf:', xf.xml);
      const { fontId, fillId, borderId, xfId, numFmtId } = xf.attrs;
      if (fontId && fonts[Number(fontId)]) parts.push(fonts[Number(fontId)].xml);
      if (fillId && fills[Number(fillId)]) parts.push(fills[Number(fillId)].xml);
      if (borderId && borders[Number(borderId)]) parts.push(borders[Number(borderId)].xml);
      if (xfId && cellStyleXfs[Number(xfId)]) parts.push(cellStyleXfs[Number(xfId)].xml);
      if (numFmtId && numFmtsMap.has(numFmtId)) parts.push(numFmtsMap.get(numFmtId));
    }
    for (const idx of [...usedDxfs].sort((a, b) => a - b)) {
      if (dxfs[idx]) parts.push('|dxf:', dxfs[idx].xml);
    }
    for (const idx of [...usedStringIdx].sort((a, b) => a - b)) {
      if (sharedStrings[idx] !== undefined) parts.push('|s:', sharedStrings[idx]);
    }

    hashes[sheet.name] = await sha256Hex(parts);
  }

  return { order, hashes };
}

export async function buildDeltaWorkbook(bufferOrZip, requestedSheetNames) {
  const zip = bufferOrZip?.entries ? bufferOrZip : parseZip(bufferOrZip);
  const wbXml = await zip.readText('xl/workbook.xml');
  const wbRelsXml = await zip.readText('xl/_rels/workbook.xml.rels');
  if (!wbXml || !wbRelsXml) throw new Error('Invalid XLSX: missing workbook metadata');

  const { wbPart, sheets, rels } = parseWorkbookIndex(zip, wbXml, wbRelsXml);
  const requestedSet = new Set(requestedSheetNames);
  const keptSheets = sheets.filter(s => requestedSet.has(s.name));
  if (!keptSheets.length || keptSheets.length !== requestedSet.size) {
    throw new Error('Requested sheets missing from workbook');
  }

  const keptNames = new Set(keptSheets.map(s => s.name));
  const keptRIds = new Set(keptSheets.map(s => s.rId));
  const indexMap = new Map(keptSheets.map((s, newIdx) => [String(s.index), String(newIdx)]));

  const keepLower = new Set();
  const replacements = new Map();

  // Filter xl/workbook.xml
  let nextWbXml = wbXml;
  const sheetsSlice = findElementSlice(nextWbXml, 'sheets');
  if (!sheetsSlice) throw new Error('Missing <sheets> in workbook.xml');
  const keptSheetTags = keptSheets.map(s => {
    return s.xml.replace(/\bstate\s*=\s*(?:"[^"]*"|'[^']*')/, 'state="visible"');
  }).join('');
  nextWbXml = `${nextWbXml.slice(0, sheetsSlice.start)}<${sheetsSlice.prefix}sheets>${keptSheetTags}</${sheetsSlice.prefix}sheets>${nextWbXml.slice(sheetsSlice.end)}`;

  for (const tag of ['pivotCaches', 'externalReferences', 'calcPr']) {
    const slice = findElementSlice(nextWbXml, tag);
    if (slice) nextWbXml = nextWbXml.slice(0, slice.start) + nextWbXml.slice(slice.end);
  }
  const viewReset = nextWbXml.replace(/<(?:[\w.-]+:)?workbookView\b([^>]*)>/g, (full, attrsText) => {
    let updated = attrsText.replace(/\b(activeTab|firstSheet)\s*=\s*(?:"[^"]*"|'[^']*')/g, '');
    const selfClose = updated.endsWith('/');
    updated = selfClose ? updated.slice(0, -1).trimEnd() : updated;
    return full.slice(0, full.indexOf('workbookView') + 12) + updated + ' activeTab="0" firstSheet="0"' + (selfClose ? '/>' : '>');
  });
  nextWbXml = viewReset;

  const defSlice = findElementSlice(nextWbXml, 'definedNames');
  if (defSlice) {
    const defs = extractDirectChildren(defSlice.xml, 'definedName');
    const keptDefs = [];
    for (const def of defs) {
      const localId = def.attrs.localSheetId;
      if (localId !== undefined) {
        if (!indexMap.has(localId)) continue;
        const mapped = indexMap.get(localId);
        keptDefs.push(def.xml.replace(/\blocalSheetId\s*=\s*(?:"[^"]*"|'[^']*')/, `localSheetId="${mapped}"`));
      } else {
        const gtIdx = def.xml.indexOf('>');
        const bodyText = gtIdx >= 0 ? def.xml.slice(gtIdx + 1) : '';
        const refMatch = /(?:'([^']*(?:''[^']*)*)'|([A-Za-z0-9_.-]+))!/.exec(bodyText);
        const refName = refMatch ? (refMatch[1] ? refMatch[1].replace(/''/g, "'") : refMatch[2]) : '';
        if (refName && !keptNames.has(refName)) continue;
        keptDefs.push(def.xml);
      }
    }
    const replacement = keptDefs.length ? `<${defSlice.prefix}definedNames>${keptDefs.join('')}</${defSlice.prefix}definedNames>` : '';
    nextWbXml = nextWbXml.slice(0, defSlice.start) + replacement + nextWbXml.slice(defSlice.end);
  }
  replacements.set(wbPart, textEncoder.encode(nextWbXml));
  keepLower.add(wbPart.toLowerCase());

  // Filter xl/_rels/workbook.xml.rels and traverse reachable sheet dependencies
  const wbRelsPart = zip.byLower.get(relsPathFor(wbPart).toLowerCase())?.name || 'xl/_rels/workbook.xml.rels';
  const keptWbRelXml = rels.filter(r => {
    if (r.type.endsWith('/calcChain') || r.type.endsWith('/externalLink') || r.type.endsWith('/pivotCacheDefinition') || r.type.endsWith('/chartsheet')) {
      return false;
    }
    if (r.type.endsWith('/worksheet') && !keptRIds.has(r.id)) return false;
    if (r.type.endsWith('/customXml') && String(r.target).includes('reloncavi-project')) return false;
    return true;
  }).map(r => r.xml).join('');
  const wbRelsSlice = findElementSlice(wbRelsXml, 'Relationships');
  const nextWbRelsXml = wbRelsSlice
    ? replaceElementBody(wbRelsXml, wbRelsSlice, 'Relationships', keptWbRelXml)
    : `<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">${keptWbRelXml}</Relationships>`;
  replacements.set(wbRelsPart, textEncoder.encode(nextWbRelsXml));
  keepLower.add(wbRelsPart.toLowerCase());

  const pending = [];
  for (const r of rels) {
    if (r.targetMode === 'External' || !r.resolved) continue;
    if (r.type.endsWith('/calcChain') || r.type.endsWith('/externalLink') || r.type.endsWith('/pivotCacheDefinition') || r.type.endsWith('/chartsheet')) continue;
    if (r.type.endsWith('/worksheet') && !keptRIds.has(r.id)) continue;
    if (r.type.endsWith('/customXml') && String(r.target).includes('reloncavi-project')) continue;
    if (zip.byLower.has(r.resolved.toLowerCase())) pending.push(r.resolved);
  }

  const visited = new Set();
  const keptWorksheets = [];
  while (pending.length) {
    const part = pending.pop();
    const lower = part.toLowerCase();
    if (visited.has(lower)) continue;
    visited.add(lower);
    const actual = zip.byLower.get(lower)?.name || part;
    keepLower.add(lower);
    if (keptSheets.some(s => s.part.toLowerCase() === lower)) keptWorksheets.push(actual);
    const relPath = zip.byLower.get(relsPathFor(actual).toLowerCase())?.name;
    if (relPath) {
      keepLower.add(relPath.toLowerCase());
      const relText = await zip.readText(relPath);
      for (const rel of parseRelsXml(relText, actual, zip.byLower)) {
        if (rel.targetMode !== 'External' && rel.resolved && zip.byLower.has(rel.resolved.toLowerCase())) {
          pending.push(rel.resolved);
        }
      }
    }
  }

  // Subset large sharedStrings.xml safely by replacing unused <si> entries with empty <si/> (keeps exact 0-based indices)
  const sstEntry = zip.byLower.get('xl/sharedStrings.xml'.toLowerCase());
  if (sstEntry && sstEntry.uncompSize > 128 * 1024) {
    const usedIdx = new Set();
    for (const wsPart of keptWorksheets) {
      const wsXml = (await zip.readText(wsPart)) || '';
      const re = /<(?:[\w.-]+:)?c\b([^>]*[^/])>([\s\S]*?)<\/(?:[\w.-]+:)?c>/g;
      let m;
      while ((m = re.exec(wsXml)) !== null) {
        if (parseAttrs(m[1]).t !== 's') continue;
        const vMatch = /<(?:[\w.-]+:)?v[^>]*>(\d+)<\/(?:[\w.-]+:)?v>/.exec(m[2]);
        if (vMatch) usedIdx.add(Number(vMatch[1]));
      }
    }
    const sstXml = await zip.readText(sstEntry.name);
    const sstSlice = sstXml ? findElementSlice(sstXml, 'sst') : null;
    if (sstSlice) {
      const siList = extractDirectChildren(sstSlice.xml, 'si');
      const compact = siList.map((si, idx) => (usedIdx.has(idx) ? si.xml : '<si/>')).join('');
      replacements.set(sstEntry.name, textEncoder.encode(replaceElementBody(sstXml, sstSlice, 'sst', compact)));
    }
  }

  // Filter _rels/.rels to keep only reachable root targets (strips docProps/custom.xml if excluded)
  const rootRelsEntry = zip.byLower.get('_rels/.rels');
  if (rootRelsEntry) {
    const rootRelsXml = await zip.readText(rootRelsEntry.name);
    const rootRelsSlice = findElementSlice(rootRelsXml, 'Relationships');
    const keptRoot = parseRelsXml(rootRelsXml, '', zip.byLower).filter(r => {
      if (r.targetMode === 'External') return false;
      const targetLower = (r.resolved || '').toLowerCase();
      return targetLower === wbPart.toLowerCase() || keepLower.has(targetLower);
    }).map(r => r.xml).join('');
    const nextRootRels = rootRelsSlice
      ? replaceElementBody(rootRelsXml, rootRelsSlice, 'Relationships', keptRoot)
      : `<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">${keptRoot}</Relationships>`;
    replacements.set(rootRelsEntry.name, textEncoder.encode(nextRootRels));
    keepLower.add('_rels/.rels');
  }

  // Filter [Content_Types].xml
  const ctEntry = zip.byLower.get('[content_types].xml');
  if (ctEntry) {
    const ctXml = await zip.readText(ctEntry.name);
    const typesSlice = ctXml ? findElementSlice(ctXml, 'Types') : null;
    if (typesSlice) {
      const children = extractDirectChildren(typesSlice.xml);
      const keptTypes = children.filter(c => {
        if (c.name !== 'Override') return true;
        const part = String(c.attrs.PartName || '').replace(/^\/+/, '').toLowerCase();
        return keepLower.has(part);
      }).map(c => c.xml).join('');
      replacements.set(ctEntry.name, textEncoder.encode(replaceElementBody(ctXml, typesSlice, 'Types', keptTypes)));
      keepLower.add('[content_types].xml');
    }
  }

  const zipItems = [];
  for (const name of zip.order) {
    const lower = name.toLowerCase();
    if (!keepLower.has(lower)) continue;
    if (lower.includes('reloncavi-project.xml')) continue;
    const data = replacements.get(name) || await zip.readBytes(name);
    if (data) zipItems.push({ name, data });
  }
  const deltaBytes = await buildZip(zipItems);
  return { deltaBytes, keptSheets: keptSheets.map(s => s.name) };
}

export async function computeSheetDelta(buffer, clientHashes = {}, { maxDeltaBytes = 12 * 1024 * 1024 } = {}) {
  const zip = parseZip(buffer);
  const { order, hashes } = await computeWorkbookSheetHashes(zip);
  const hasClient = clientHashes && typeof clientHashes === 'object' && Object.keys(clientHashes).length > 0;
  if (!hasClient) {
    return {
      mode: 'full',
      full_required: true,
      sheet_order: order,
      sheet_hashes: hashes,
      changed_sheets: order,
      deleted_sheets: [],
      deltaBytes: null,
    };
  }
  const changedSheets = order.filter(name => clientHashes[name] !== hashes[name]);
  const remoteSet = new Set(order);
  const deletedSheets = Object.keys(clientHashes).filter(name => !remoteSet.has(name));

  if (!changedSheets.length && !deletedSheets.length) {
    return {
      mode: 'metadata',
      full_required: false,
      sheet_order: order,
      sheet_hashes: hashes,
      changed_sheets: [],
      deleted_sheets: [],
      deltaBytes: null,
    };
  }
  if (!changedSheets.length) {
    return {
      mode: 'delta',
      full_required: false,
      sheet_order: order,
      sheet_hashes: hashes,
      changed_sheets: [],
      deleted_sheets: deletedSheets,
      deltaBytes: null,
    };
  }
  if (changedSheets.length > 1 && changedSheets.length >= order.length * 0.65) {
    return {
      mode: 'full',
      full_required: true,
      sheet_order: order,
      sheet_hashes: hashes,
      changed_sheets: changedSheets,
      deleted_sheets: deletedSheets,
      deltaBytes: null,
    };
  }
  const { deltaBytes } = await buildDeltaWorkbook(zip, changedSheets);
  if (deltaBytes.byteLength > maxDeltaBytes || (changedSheets.length >= order.length && deltaBytes.byteLength >= zip.size * 0.9)) {
    return {
      mode: 'full',
      full_required: true,
      sheet_order: order,
      sheet_hashes: hashes,
      changed_sheets: changedSheets,
      deleted_sheets: deletedSheets,
      deltaBytes: null,
    };
  }
  return {
    mode: 'delta',
    full_required: false,
    sheet_order: order,
    sheet_hashes: hashes,
    changed_sheets: changedSheets,
    deleted_sheets: deletedSheets,
    deltaBytes,
  };
}
