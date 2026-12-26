import os
import sys
from pathlib import Path
from .base import *  # noqa: F401, F403
from .database import build_postgres_config, is_running_migrations, is_running_tests


def _split_csv_env(var_name, default, strip_trailing_slash=False):
    raw = os.getenv(var_name, '')
    items = [entry.strip() for entry in raw.split(',') if entry.strip()]
    if strip_trailing_slash:
        items = [entry.rstrip('/') for entry in items if entry.rstrip('/')]
    return items or list(default)


DEBUG = False
IS_COLLECTSTATIC = 'collectstatic' in sys.argv

ALLOWED_HOSTS = _split_csv_env(
    'ALLOWED_HOSTS',
    ['life.applytrackai.in', '.onrender.com', 'localhost', '127.0.0.1'],
)
CSRF_TRUSTED_ORIGINS = _split_csv_env(
    'CSRF_TRUSTED_ORIGINS',
    ['https://life.applytrackai.in', 'https://*.onrender.com'],
    strip_trailing_slash=True,
)

if not IS_COLLECTSTATIC and (
    not os.getenv('SECRET_KEY', '').strip() or SECRET_KEY.startswith(('insecure-', 'django-insecure-'))
):
    raise ValueError("SECRET_KEY environment variable must be configured with a non-default value in production.")

# Production Database (PostgreSQL — SQLite fallback is strictly disabled)
database_url = os.getenv('DATABASE_URL', '').strip()
if not database_url:
    if IS_COLLECTSTATIC:
        # Allow build-stage collectstatic before runtime DB injection without falling back to SQLite.
        DATABASES = {'default': {'ENGINE': 'django.db.backends.dummy'}}
    else:
        raise ValueError("DATABASE_URL environment variable must be set in production.")
else:
    direct_database_url = os.getenv('DIRECT_DATABASE_URL', '').strip()
    test_database_url = os.getenv('TEST_DATABASE_URL', '').strip()

    if is_running_tests():
        if not test_database_url:
            raise ValueError(
                "Refusing to run test suite against production DATABASE_URL without an isolated TEST_DATABASE_URL."
            )
        if test_database_url == database_url:
            raise ValueError("TEST_DATABASE_URL must never match production DATABASE_URL.")
        DATABASES = {'default': build_postgres_config(test_database_url, 'TEST_DATABASE_URL')}
    else:
        runtime_url = direct_database_url if (direct_database_url and is_running_migrations()) else database_url
        DATABASES = {'default': build_postgres_config(runtime_url, 'DATABASE_URL')}

# Static Files & WhiteNoise Production Serving
STATIC_URL = '/static/'
_default_prod_static_root = (
    Path('/app/staticfiles')
    if (os.name != 'nt' and Path('/app').is_dir())
    else (BASE_DIR / 'staticfiles')
)
STATIC_ROOT = Path(os.getenv('STATIC_ROOT', str(_default_prod_static_root)))
STORAGES = {
    'default': {
        'BACKEND': 'django.core.files.storage.FileSystemStorage',
    },
    'staticfiles': {
        'BACKEND': 'whitenoise.storage.CompressedManifestStaticFilesStorage',
    },
}
# Retain original unhashed paths alongside hashed bundles for Service Worker & manifest icon URLs.
WHITENOISE_KEEP_ONLY_HASHED_FILES = False

# Production HTTPS and Reverse Proxy Headers (Coolify/Traefik/Render)
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
SECURE_SSL_REDIRECT = os.getenv('SECURE_SSL_REDIRECT', 'True').lower() == 'true'
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SESSION_COOKIE_HTTPONLY = True
CSRF_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = 'Lax'
CSRF_COOKIE_SAMESITE = 'Lax'

SECURE_BROWSER_XSS_FILTER = True
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = 'DENY'
