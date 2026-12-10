"""Small authenticated HTTPS client. Never reads Vault or PostgreSQL."""
import functools, json, ssl, time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener
from urllib.parse import urlsplit

class CloudError(Exception):
    def __init__(self, message, status=503):
        self.status=status
        super().__init__(message)


class SameOriginRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).netloc != urlsplit(req.full_url).netloc or urlsplit(newurl).scheme != 'https':
            raise CloudError('La solicitud intentó salir del servicio autorizado.')
        return super().redirect_request(req, fp, code, msg, headers, newurl)

@functools.lru_cache(maxsize=1)
def tls_context():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        # The Windows preview uses the OS trust store. Android bundles certifi.
        return ssl.create_default_context()

class SessionClient:
    """A background transfer retains its original account across UI changes."""
    def __init__(self,session):
        import copy
        self.session=copy.deepcopy(session)
    def renew(self,value):
        from . import engine
        self.session=value
        with engine.lock:
            if engine.principal and engine.principal['user']['principal_id']==value['user']['principal_id'] and engine.principal['user']['company_id']==value['user']['company_id']:
                engine.renew_session(value)
    def request(self,path,data=None,**kwargs):
        return request(path,data,_context=self,**kwargs)

def request(path, data=None, *, method=None, output=None, body_file=None, content_type=None,
            binary=None,extra_headers=None,_retry=True,_context=None,_photo=False,timeout=120):
    from . import engine
    base=engine.config['apiBase'].rstrip('/')
    if not base.startswith('https://') or not base.split('/')[2].endswith('.supabase.co'):
        raise CloudError('La dirección del servicio no es válida.')
    if not path.startswith('/') or '..' in path:
        raise CloudError('Solicitud de servicio no válida.')
    headers={'Content-Type':content_type or 'application/json','Accept':'application/json'}
    if engine.config.get('publishableKey'):
        headers['apikey']=engine.config['publishableKey']
    session=_context.session if _context else engine.principal
    if session:
        headers['Authorization']='Bearer '+session['access_token']
    raw=json.dumps(data).encode() if data is not None else None
    if binary is not None:
        raw=binary
    headers.update(extra_headers or {})
    source=None
    if body_file:
        source=Path(body_file).open('rb')
        raw=source
        headers['Content-Length']=str(Path(body_file).stat().st_size)
    req=Request(base+path,data=raw,headers=headers,method=method or ('POST' if raw is not None else 'GET'))
    try:
        opener = build_opener(HTTPSHandler(context=tls_context()), SameOriginRedirect())
        with opener.open(req, timeout=timeout) as response:
            if _photo:
                limit = 5 * 1024 * 1024
                content = response.read(limit + 1)
                if response.headers.get_content_type() != 'image/jpeg' or not 0 < len(content) <= limit:
                    raise CloudError('La imagen recibida no es válida.')
                return content
            if output:
                import shutil
                with Path(output).open('wb') as out:
                    shutil.copyfileobj(response,out)
                return {'headers':dict(response.headers),'size':Path(output).stat().st_size}
            return json.load(response)
    except HTTPError as error:
        if (error.code==401 and _retry and path not in ('/auth/login','/auth/refresh','/auth/logout')
                and session and session.get('refresh_token')):
            error.close()
            renewed=request('/auth/refresh',{'refresh_token':session['refresh_token']},_retry=False,_context=_context,timeout=timeout)
            identity=renewed.get('user',{})
            if (identity.get('company_id')!=session['user']['company_id']
                    or identity.get('principal_id')!=session['user']['principal_id']):
                raise CloudError('La sesión cambió. Inicia sesión nuevamente.',401)
            if _context:
                _context.renew(renewed)
            else:
                engine.renew_session(renewed)
            return request(path,data,method=method,output=output,body_file=body_file,
                           content_type=content_type,binary=binary,extra_headers=extra_headers,_retry=False,_context=_context,_photo=_photo,timeout=timeout)
        try:
            value=json.loads(error.read(16384))
            message=value.get('error','No se pudo completar la operación compartida.')
        except (ValueError,UnicodeError):
            message='No se pudo conectar al servicio compartido.'
        raise CloudError(message,error.code) from None
    except (URLError,TimeoutError,OSError):
        raise CloudError('Sin conexión con la nube. Tus cambios siguen guardados en este dispositivo.') from None
    finally:
        if source:
            source.close()


def binary_response(path):
    return request(path, _photo=True)
