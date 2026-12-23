"""Small authenticated HTTPS client with persistent TLS connection pooling."""
import functools, http.client, json, ssl, threading, time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener
from urllib.parse import urlsplit


class CloudError(Exception):
    def __init__(self, message, status=503):
        self.status = status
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


class KeepAliveHTTPSHandler(HTTPSHandler):
    """Reuse HTTPS connections across sequential API and chunk uploads."""

    _lock = threading.Lock()
    _pool = {}
    _IDLE_TTL = 15.0

    def _borrow(self, host, timeout):
        key = (host, id(self._context))
        now = time.monotonic()
        expired = []
        borrowed = None
        with self._lock:
            bucket = self._pool.get(key)
            while bucket:
                released_at, conn = bucket.pop()
                if conn.sock is None or now - released_at > self._IDLE_TTL:
                    expired.append(conn)
                    continue
                borrowed = conn
                break
        for conn in expired:
            try:
                conn.close()
            except OSError:
                pass
        if borrowed is not None:
            try:
                borrowed.timeout = timeout
                borrowed.sock.settimeout(timeout)
                return borrowed, True
            except OSError:
                try:
                    borrowed.close()
                except OSError:
                    pass
        return http.client.HTTPSConnection(host, timeout=timeout, context=self._context), False

    def _release(self, host, conn):
        if conn is None or conn.sock is None:
            return
        key = (host, id(self._context))
        evicted = None
        with self._lock:
            bucket = self._pool.setdefault(key, [])
            if len(bucket) < 4:
                bucket.append((time.monotonic(), conn))
                return
            evicted = conn
        if evicted is not None:
            try:
                evicted.close()
            except OSError:
                pass

    def https_open(self, req):
        host = req.host
        if not host:
            raise URLError('no host given')

        headers = dict(req.unredirected_hdrs)
        headers.update({k: v for k, v in req.headers.items() if k not in headers})
        headers['Connection'] = 'keep-alive'
        headers = {name.title(): val for name, val in headers.items()}

        if req._tunnel_host:
            return self.do_open(http.client.HTTPSConnection, req, context=self._context)

        retryable = req.data is None or isinstance(req.data, (bytes, bytearray))
        idempotent_method = req.get_method().upper() in ('GET', 'HEAD', 'PUT')
        last_exc = None
        for attempt in range(2 if retryable else 1):
            conn, reused = self._borrow(host, req.timeout)
            sent_request = False
            try:
                conn.request(
                    req.get_method(), req.selector, req.data, headers,
                    encode_chunked=req.has_header('Transfer-encoding'),
                )
                sent_request = True
                response = conn.getresponse()
            except (http.client.RemoteDisconnected, http.client.BadStatusLine, ConnectionResetError, BrokenPipeError, ssl.SSLEOFError) as exc:
                try:
                    conn.close()
                except OSError:
                    pass
                last_exc = exc
                if attempt == 0 and (reused or idempotent_method):
                    if not reused:
                        time.sleep(0.35)
                    continue
                raise URLError(exc)
            except OSError as err:
                try:
                    conn.close()
                except OSError:
                    pass
                last_exc = err
                if attempt == 0 and (reused or not sent_request or idempotent_method):
                    if not reused:
                        time.sleep(0.35)
                    continue
                raise URLError(err)

            orig_close = response.close

            def close_and_pool(resp=response, connection=conn, target_host=host, orig=orig_close):
                reusable = False
                try:
                    reusable = resp.isclosed() and not resp.will_close
                except Exception:
                    reusable = False
                orig()
                if reusable:
                    self._release(target_host, connection)
                else:
                    try:
                        connection.close()
                    except OSError:
                        pass

            response.close = close_and_pool
            response.url = req.get_full_url()
            response.msg = response.reason
            return response

        raise URLError(last_exc)


@functools.lru_cache(maxsize=2)
def _https_handler(context):
    return KeepAliveHTTPSHandler(context=context)


class SessionClient:
    """A background transfer retains its original account across UI changes."""

    def __init__(self, session):
        import copy
        self.session = copy.deepcopy(session)
        self._refresh_lock = threading.Lock()

    def renew(self, value):
        from . import engine
        self.session = value
        with engine.lock:
            if (engine.principal and engine.principal['user']['principal_id'] == value['user']['principal_id']
                    and engine.principal['user']['company_id'] == value['user']['company_id']):
                engine.renew_session(value)

    def request(self, path, data=None, **kwargs):
        return request(path, data, _context=self, **kwargs)


_refresh_lock = threading.Lock()


def request(path, data=None, *, method=None, output=None, body_file=None, content_type=None,
            binary=None, extra_headers=None, _retry=True, _context=None, _photo=False, timeout=120):
    from . import engine
    base = engine.config['apiBase'].rstrip('/')
    if not base.startswith('https://') or not base.split('/')[2].endswith('.supabase.co'):
        raise CloudError('La dirección del servicio no es válida.')
    if not path.startswith('/') or '..' in path:
        raise CloudError('Solicitud de servicio no válida.')
    headers = {'Content-Type': content_type or 'application/json', 'Accept': 'application/json'}
    if engine.config.get('publishableKey'):
        headers['apikey'] = engine.config['publishableKey']
    session = _context.session if _context else engine.principal
    if session:
        headers['Authorization'] = 'Bearer ' + session['access_token']
    raw = json.dumps(data).encode() if data is not None else None
    if binary is not None:
        raw = binary
    headers.update(extra_headers or {})
    source = None
    if body_file:
        source = Path(body_file).open('rb')
        raw = source
        headers['Content-Length'] = str(Path(body_file).stat().st_size)
    req = Request(base + path, data=raw, headers=headers, method=method or ('POST' if raw is not None else 'GET'))
    try:
        opener = build_opener(_https_handler(tls_context()), SameOriginRedirect())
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
                    shutil.copyfileobj(response, out)
                return {'headers': dict(response.headers), 'size': Path(output).stat().st_size}
            return json.load(response)
    except HTTPError as error:
        if (error.code == 401 and _retry and path not in ('/auth/login', '/auth/refresh', '/auth/logout')
                and session and session.get('refresh_token')):
            error.close()
            guard = _refresh_lock
            with guard:
                current_session = _context.session if _context else engine.principal
                shared_session = engine.principal if (
                    _context and engine.principal
                    and engine.principal.get('user', {}).get('company_id') == session['user']['company_id']
                    and engine.principal.get('user', {}).get('principal_id') == session['user']['principal_id']
                ) else None
                if shared_session and shared_session.get('access_token') != session.get('access_token'):
                    renewed = shared_session
                    if _context:
                        _context.session = dict(shared_session)
                elif current_session and current_session.get('access_token') != session.get('access_token'):
                    renewed = current_session
                else:
                    renewed = request('/auth/refresh', {'refresh_token': (shared_session or current_session or session)['refresh_token']}, _retry=False, _context=_context, timeout=timeout)
                    identity = renewed.get('user', {})
                    if (identity.get('company_id') != session['user']['company_id']
                            or identity.get('principal_id') != session['user']['principal_id']):
                        raise CloudError('La sesión cambió. Inicia sesión nuevamente.', 401)
                    if _context:
                        _context.renew(renewed)
                    else:
                        engine.renew_session(renewed)
            return request(path, data, method=method, output=output, body_file=body_file,
                           content_type=content_type, binary=binary, extra_headers=extra_headers,
                           _retry=False, _context=_context, _photo=_photo, timeout=timeout)
        try:
            value = json.loads(error.read(16384))
            message = value.get('error', 'No se pudo completar la operación compartida.')
        except (ValueError, UnicodeError):
            message = 'No se pudo conectar al servicio compartido.'
        error.close()
        raise CloudError(message, error.code) from None
    except (URLError, TimeoutError, OSError):
        raise CloudError('Sin conexión con la nube. Tus cambios siguen guardados en este dispositivo.') from None
    finally:
        if source:
            source.close()


def binary_response(path):
    return request(path, _photo=True)
