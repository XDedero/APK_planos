from django.apps import AppConfig


def _configure_sqlite_connection(sender, connection, **kwargs):
    if connection.vendor != 'sqlite':
        return
    name = str(connection.settings_dict.get('NAME') or '')
    if not name or name == ':memory:' or name.startswith('file:memorydb'):
        return
    with connection.cursor() as cursor:
        cursor.execute('PRAGMA journal_mode=WAL;')
        cursor.execute('PRAGMA synchronous=NORMAL;')
        cursor.execute('PRAGMA busy_timeout=30000;')
        cursor.execute('PRAGMA temp_store=MEMORY;')
        cursor.execute('PRAGMA cache_size=-16000;')


class AndroidRuntimeConfig(AppConfig):
    name = 'android_runtime'
    default_auto_field = 'django.db.models.BigAutoField'
    def ready(self):
        import sys
        from django.db.backends.signals import connection_created
        from . import device_push
        from . import hooks
        sys.modules['mobileApp.device_push'] = device_push
        hooks.install()
        connection_created.connect(_configure_sqlite_connection, dispatch_uid='android-sqlite-pragmas')
