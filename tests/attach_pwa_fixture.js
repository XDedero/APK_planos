// Use the unchanged PWA writer to test interoperability, never a mirrored writer.
const fs = require('node:fs');
const [writer, workbook, manifest, source, key, output] = process.argv.slice(2);
require(writer).attachMetadata(fs.readFileSync(workbook), JSON.parse(fs.readFileSync(manifest, 'utf8')),
  fs.readFileSync(source), key).then(bytes => fs.writeFileSync(output, bytes)).catch(error => {
    console.error(error.message); process.exitCode = 1;
  });
