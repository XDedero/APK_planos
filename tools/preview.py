"""Loopback development harness. The APK itself does not run an HTTP server."""
import json,re,sys,secrets,mimetypes,threading
from pathlib import Path
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from urllib.parse import urlsplit
ROOT=Path(__file__).resolve().parents[1]
_gradle_text=(ROOT/'android/app/build.gradle.kts').read_text(encoding='utf-8')
_version_match=re.search(r'planosVersionName"\)\.getOrElse\("([^"]+)"\)',_gradle_text)
PREVIEW_VERSION=_version_match.group(1) if _version_match else '0.2.8'
sys.path.insert(0,str(ROOT/'python'))
from android_runtime import engine
engine.initialize(str(ROOT/'.private/preview'),(ROOT/'web/app-config.json').read_text())
NONCE=secrets.token_urlsafe(32)
class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def respond(self,status,body,headers=None):
        self.send_response(status)
        for key,value in (headers or {}).items():
            if key.lower() not in ('content-length','set-cookie','connection'):
                self.send_header(key,str(value))
        self.send_header('Content-Length',str(len(body)));self.send_header('Cache-Control','no-store');self.end_headers();self.wfile.write(body)
    def do_GET(self):
        path=urlsplit(self.path).path
        if self.headers.get('Host') not in ('127.0.0.1:8766','localhost:8766'):
            self.respond(403,b'Forbidden');return
        if path.startswith(('/static/','/native/')):
            file=(ROOT/'android/app/src/main/assets'/path.lstrip('/')) if path.startswith('/static/') else ROOT/'web'/path.lstrip('/')
            if '..' in path or not file.is_file():self.respond(404,b'Not found');return
            media='application/javascript' if file.suffix in ('.js','.mjs') else mimetypes.guess_type(str(file))[0] or 'application/octet-stream'
            self.respond(200,file.read_bytes(),{'Content-Type':media});return
        result=json.loads(engine.resource('https://appassets.androidplatform.net'+self.path))
        data=Path(result['file']).read_bytes() if 'file' in result else result.get('text','').encode()
        if 'text/html' in result['headers'].get('Content-Type',''):
            shim='<script>const pf=window.fetch.bind(window);window.PlanosNative={postMessage(m){pf("/__native__",{method:"POST",headers:{"Content-Type":"application/json","X-Preview-Session":'+json.dumps(NONCE)+'},body:m}).then(r=>r.text()).then(data=>this.onmessage({data}));}};</script>'
            data=data.replace(b'<script src="/native/transport.js">',shim.encode()+b'<script src="/native/transport.js">')
        self.respond(result['status'],data,result['headers'])
    def do_POST(self):
        if (self.path!='/__native__' or self.headers.get('Origin')!='http://127.0.0.1:8766' or self.headers.get('X-Preview-Session')!=NONCE):
            self.respond(403,b'Forbidden');return
        length=int(self.headers.get('Content-Length','0'))
        if length>2*1024*1024:self.respond(413,b'Too large');return
        data=json.loads(self.rfile.read(length));result={'id':data['id']}
        try:
            if data['type']=='request':
                request=data['request'];url=urlsplit(request['url']);request['url']='https://appassets.androidplatform.net'+url.path+('?' + url.query if url.query else '')
                result['result']=json.loads(engine.dispatch(json.dumps(request)))
            elif data['type']=='upload':result['result']=engine.upload_chunk(data['file'],data['data'],data.get('last',False),data.get('expectedUser',''))
            elif data['type']=='sync':result['result']=json.loads(engine.sync())
            elif data['type']=='app-version':result['result']={'version':PREVIEW_VERSION}
            elif data['type']=='check-update':result['result']={'version':PREVIEW_VERSION,'currentVersion':PREVIEW_VERSION,'available':False}
            else:result['error']='La exportación nativa se prueba dentro de Android.'
        except Exception:result['error']='No se pudo completar la operación de prueba.'
        self.respond(200,json.dumps(result).encode(),{'Content-Type':'application/json'})
server=ThreadingHTTPServer(('127.0.0.1',8766),Handler)
print('Vista previa local: http://127.0.0.1:8766',flush=True)
server.serve_forever()
