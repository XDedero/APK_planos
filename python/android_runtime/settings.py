import os
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
APP_DATA_DIR = Path(os.environ['PLANOS_ANDROID_DATA'])
APP_DATA_DIR.mkdir(parents=True, exist_ok=True)
BASE_DIR = ROOT
SECRET_KEY = os.environ['PLANOS_ANDROID_SECRET']
DEBUG = False
ALLOWED_HOSTS = ['appassets.androidplatform.net', 'testserver']
ROOT_URLCONF = 'android_runtime.urls'
INSTALLED_APPS = ['django.contrib.auth', 'django.contrib.contenttypes', 'django.contrib.sessions', 'django.contrib.messages',
                  'mobileApp', 'android_runtime.apps.AndroidRuntimeConfig']
MIDDLEWARE = ['django.contrib.sessions.middleware.SessionMiddleware', 'django.middleware.common.CommonMiddleware',
              'django.middleware.csrf.CsrfViewMiddleware','django.contrib.auth.middleware.AuthenticationMiddleware',
              'django.contrib.messages.middleware.MessageMiddleware', 'android_runtime.middleware.LocalIdentityMiddleware']
TEMPLATES = [{'BACKEND':'django.template.backends.django.DjangoTemplates','APP_DIRS':True,
              'OPTIONS':{'context_processors':['django.template.context_processors.request','django.contrib.auth.context_processors.auth',
                                               'django.contrib.messages.context_processors.messages']}}]
DATABASES = {'default': {'ENGINE':'django.db.backends.sqlite3','NAME':APP_DATA_DIR/'guest/db.sqlite3',
                         'OPTIONS': {'timeout': 30, 'transaction_mode': 'IMMEDIATE'}}}
STORAGES = {'default':{'BACKEND':'django.core.files.storage.FileSystemStorage'}, 'staticfiles':{'BACKEND':'django.contrib.staticfiles.storage.StaticFilesStorage'}}
MEDIA_ROOT = APP_DATA_DIR/'guest/media'
STATIC_URL = '/static/'
MEDIA_URL = '/media/'
PLANOS_CLOUD_MODE = False
PLANOS_ANDROID = True
APP_SHARED_ACCOUNTS = False
LANGUAGE_CODE = 'es-cl'
TIME_ZONE = 'America/Santiago'
USE_TZ = True
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
PLAN_UPLOAD_MAX_BYTES = 20 * 1024 * 1024
PLANOS_FILE_CACHE_BYTES = 0
DXF_MOTOR_KEYWORD = 'MOTOR'
SESSION_COOKIE_SECURE = True
SESSION_COOKIE_HTTPONLY = True
FILE_UPLOAD_MAX_MEMORY_SIZE = 1024 * 1024
DATA_UPLOAD_MAX_MEMORY_SIZE = 8 * 1024 * 1024
AUTH_PASSWORD_VALIDATORS = []
LOGGING = {'version':1,'disable_existing_loggers':False,
           'handlers':{'private_errors':{'class':'logging.FileHandler','filename':APP_DATA_DIR/'runtime-errors.log','level':'ERROR'}},
           'loggers':{'django.request':{'handlers':['private_errors'],'propagate':False,'level':'ERROR'}}}
