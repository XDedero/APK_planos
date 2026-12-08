class LocalIdentityMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response
    def __call__(self, request):
        from .engine import current_user,principal
        from django.http import JsonResponse
        import time
        user = current_user()
        if principal and time.time() > principal.get('offline_until',0):
            user = None
        if user is not None:
            request.user = user
        expected=request.headers.get('X-Reloncavi-Expected-User')
        actual=str(principal['user']['company_id'])+':'+str(principal['user']['principal_id']) if principal and user else ''
        if expected and expected != actual:
            return JsonResponse({'error':'La sesión cambió. Vuelve a abrir este documento.'},status=409)
        return self.get_response(request)

    def process_exception(self,request,exception):
        if request.path.startswith('/api/'):
            import logging
            from django.http import JsonResponse,Http404
            from django.core.exceptions import ValidationError,PermissionDenied
            if isinstance(exception,Http404):
                return JsonResponse({'error':'El documento ya no está disponible en esta copia local.'},status=404)
            if isinstance(exception,PermissionDenied):
                return JsonResponse({'error':'No tienes permiso para realizar esta operación.'},status=403)
            if isinstance(exception,ValidationError):
                return JsonResponse({'error':' '.join(exception.messages)},status=400)
            logging.getLogger('django.request').error('Local endpoint error: %s',type(exception).__name__,exc_info=True)
            return JsonResponse({'error':'No se pudo completar la operación local. Tus documentos guardados se conservan.'},status=500)
        return None
