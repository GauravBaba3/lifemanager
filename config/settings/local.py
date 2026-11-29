import os
from .base import *  # noqa: F401, F403
from .database import (
    build_postgres_config,
    build_sqlite_fallback,
    is_running_migrations,
    is_running_tests,
)

DEBUG = True

ALLOWED_HOSTS = ['localhost', '127.0.0.1', '0.0.0.0', '*']

database_url = os.getenv('DATABASE_URL', '').strip()
direct_database_url = os.getenv('DIRECT_DATABASE_URL', '').strip()
test_database_url = os.getenv('TEST_DATABASE_URL', '').strip()

if is_running_tests():
    # Keep automated tests strictly isolated from any live DATABASE_URL in .env.
    if test_database_url:
        if database_url and test_database_url == database_url:
            raise ValueError("TEST_DATABASE_URL must never point to the same database as DATABASE_URL.")
        DATABASES = {'default': build_postgres_config(test_database_url, 'TEST_DATABASE_URL')}
    else:
        DATABASES = {'default': build_sqlite_fallback(BASE_DIR)}
else:
    runtime_url = direct_database_url if (direct_database_url and is_running_migrations()) else database_url
    if runtime_url:
        DATABASES = {'default': build_postgres_config(runtime_url, 'DATABASE_URL')}
    else:
        # Local development fallback only; production disables SQLite entirely.
        DATABASES = {'default': build_sqlite_fallback(BASE_DIR)}

# Simpler staticfiles storage for local development
STORAGES['staticfiles'] = {
    'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage',
}

# Email backend for development
EMAIL_BACKEND = 'django.core.mail.backends.console.EmailBackend'
