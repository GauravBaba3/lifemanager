import os
import sys
from .base import *  # noqa: F401, F403
from .database import build_postgres_config, is_running_migrations, is_running_tests

DEBUG = False

# Host configuration
allowed_hosts_env = os.getenv('ALLOWED_HOSTS', '')
if allowed_hosts_env:
    ALLOWED_HOSTS = [host.strip() for host in allowed_hosts_env.split(',') if host.strip()]
else:
    ALLOWED_HOSTS = ['.onrender.com', 'localhost', '127.0.0.1']

# CSRF Trusted Origins
csrf_origins_env = os.getenv('CSRF_TRUSTED_ORIGINS', '')
if csrf_origins_env:
    CSRF_TRUSTED_ORIGINS = [origin.strip() for origin in csrf_origins_env.split(',') if origin.strip()]
else:
    CSRF_TRUSTED_ORIGINS = ['https://*.onrender.com']

if 'collectstatic' not in sys.argv and (
    not os.getenv('SECRET_KEY', '').strip() or SECRET_KEY.startswith(('insecure-', 'django-insecure-'))
):
    raise ValueError("SECRET_KEY environment variable must be configured with a non-default value in production.")

# Production Database (NeonDB PostgreSQL — SQLite fallback is strictly disabled)
database_url = os.getenv('DATABASE_URL', '').strip()
if not database_url:
    raise ValueError("DATABASE_URL environment variable must be set in production.")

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

# Production HTTPS and Cookie Security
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
