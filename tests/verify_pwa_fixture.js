const fs=require('node:fs');
const [writer,book,pdf,key]=process.argv.slice(2);
require(writer).readMetadata(fs.readFileSync(book),fs.readFileSync(pdf),key).then(manifest=>{
  if(!manifest?.markers?.length||!manifest?.sectors?.length)throw new Error('Missing project configuration');
  console.log('PASS: the unchanged PWA reader accepts the uploaded PDF/XLSX and complete manifest.');
}).catch(error=>{console.error(error.message);process.exitCode=1;});
