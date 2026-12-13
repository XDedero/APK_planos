/* Convert device spreadsheets without blocking the plan editor. */
const maxUnpackedBytes = 100 * 1024 * 1024;
const oleSignature = [0xd0, 0xcf, 0x11, 0xe0, 0xa1, 0xb1, 0x1a, 0xe1];

async function checkFormat(input, extension, zipUrl) {
    const bytes = new Uint8Array(input);
    if (extension === '.xls') {
        const ole = oleSignature.every((byte, index) => bytes[index] === byte);
        const biff = bytes[0] === 0x09 && [0, 2, 4, 8].includes(bytes[1]);
        if (ole || biff) return true;
    }
    if (extension === '.xml' || extension === '.xls') {
        // Excel 2003 XML was also distributed with the .xls extension.
        const encoding = bytes[0] === 0xff && bytes[1] === 0xfe ? 'utf-16le'
            : bytes[0] === 0xfe && bytes[1] === 0xff ? 'utf-16be' : 'utf-8';
        const header = new TextDecoder(encoding).decode(bytes.subarray(0, 8192));
        return /<(?:[\w.-]+:)?Workbook\b[^>]*\burn:schemas-microsoft-com:office:spreadsheet\b/.test(header);
    }

    importScripts(zipUrl);
    const archive = await JSZip.loadAsync(input).catch(() => null);
    if (!archive) return false;
    const entries = Object.values(archive.files);
    // JSZip reads ZIP directory sizes without inflating the entries.
    const unpackedBytes = entries.reduce((total, entry) => total + (entry._data.uncompressedSize || 0), 0);
    if (entries.length > 5000 || unpackedBytes > maxUnpackedBytes) {
        throw new Error('El contenido descomprimido de la planilla es demasiado grande.');
    }
    if (extension === '.ods') {
        const mimetype = archive.file('mimetype');
        return Boolean(archive.file('content.xml') && mimetype &&
            mimetype._data.uncompressedSize < 100 &&
            await mimetype.async('string').catch(() => null) === 'application/vnd.oasis.opendocument.spreadsheet');
    }
    const workbookPart = extension === '.xlsb' ? 'xl/workbook.bin' : 'xl/workbook.xml';
    return Boolean(archive.file('[Content_Types].xml') && archive.file(workbookPart));
}

self.onmessage = async ({ data: { input, extension, zipUrl, sheetjsUrl } }) => {
    try {
        if (!await checkFormat(input, extension, zipUrl)) {
            self.postMessage({ error: `El archivo no es una planilla ${extension} válida o está protegido con contraseña.` });
            return;
        }
    } catch (error) {
        self.postMessage({ error: error.message });
        return;
    }

    try {
        importScripts(sheetjsUrl);
        const workbook = XLSX.read(input, { cellFormula: false, cellNF: true, cellStyles: true, bookVBA: false });
        const sheets = workbook.Workbook?.Sheets;
        const worksheetNames = workbook.SheetNames.filter(name => {
            const sheet = workbook.Sheets[name];
            return sheet && !sheet['!type'];
        });
        if (!worksheetNames.length) {
            self.postMessage({ error: 'El archivo debe contener al menos una hoja de cálculo.' });
            return;
        }
        if (sheets && worksheetNames.length !== workbook.SheetNames.length) {
            workbook.Workbook.Sheets = worksheetNames.map(name => sheets[workbook.SheetNames.indexOf(name)]);
            // Defined names can refer to excluded sheets by their original index.
            delete workbook.Workbook.Names;
        }
        workbook.SheetNames = worksheetNames;
        for (const name of worksheetNames) {
            const sheet = workbook.Sheets[name];
            if (!sheet) continue;
            for (const ref of Object.keys(sheet)) {
                if (!ref.startsWith('!') && sheet[ref] && 'f' in sheet[ref]) delete sheet[ref].f;
            }
            for (const listKey of ['!cols', '!rows']) {
                const entries = sheet[listKey];
                if (!Array.isArray(entries)) continue;
                for (const entry of entries) {
                    if (entry && 'level' in entry) {
                        if (entry.outlineLevel == null) entry.outlineLevel = entry.level;
                        delete entry.level;
                    }
                }
            }
        }
        const output = XLSX.write(workbook, { type: 'array', bookType: 'xlsx', compression: true, cellStyles: true });
        self.postMessage({ output }, [output]);
    } catch {
        self.postMessage({ error: `No se pudo convertir el archivo ${extension}. Revise que sea válido y que no tenga contraseña.` });
    }
};
