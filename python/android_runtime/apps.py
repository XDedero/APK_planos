from django.apps import AppConfig

class AndroidRuntimeConfig(AppConfig):
    name = 'android_runtime'
    default_auto_field = 'django.db.models.BigAutoField'
    def ready(self):
        import sys
        from . import device_push
        from . import hooks
        sys.modules['mobileApp.device_push'] = device_push
        hooks.install()
