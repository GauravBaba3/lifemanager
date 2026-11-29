"""Shared database URL parsing, SSL, serverless lifecycle, and test-isolation helpers."""

import os
import sys
from urllib.parse import parse_qs, urlsplit

import dj_database_url

POSTGRES_SCHEMES = ('postgres', 'postgresql')


def is_running_tests(argv=None, env=None):
    """Return True when Django's test runner is active."""
    args = sys.argv if argv is None else argv
    environ = os.environ if env is None else env
    return 'test' in args or environ.get('DJANGO_TEST_MODE') == '1'


def is_running_migrations(argv=None):
    """Return True when running schema migrations."""
    args = sys.argv if argv is None else argv
    return 'migrate' in args


def inspect_postgres_url(url, var_name='DATABASE_URL'):
    """
    Validate PostgreSQL connection URI syntax without ever exposing credentials.
    Returns safe structural metadata dictionary.
    """
    raw = (url or '').strip()
    if not raw:
        raise ValueError(f"{var_name} must not be empty.")

    parsed = urlsplit(raw)
    if parsed.scheme.lower() not in POSTGRES_SCHEMES:
        raise ValueError(
            f"{var_name} must use a postgresql:// or postgres:// scheme (SQLite is not allowed)."
        )
    if not parsed.hostname:
        raise ValueError(f"{var_name} is missing a database host.")
    db_name = parsed.path.lstrip('/')
    if not db_name:
        raise ValueError(f"{var_name} is missing a database name.")

    query = parse_qs(parsed.query)
    sslmode = (query.get('sslmode', [''])[-1] or '').lower()
    host_lower = parsed.hostname.lower()
    is_neon = host_lower.endswith('.neon.tech') or host_lower == 'neon.tech'
    is_pooled = '-pooler' in host_lower

    return {
        'scheme': 'postgresql',
        'provider': 'NeonDB' if is_neon else 'PostgreSQL',
        'is_neon': is_neon,
        'is_pooled': is_pooled,
        'sslmode': sslmode or 'require (enforced)',
        'has_explicit_ssl_require': sslmode == 'require',
        'has_credentials': bool(parsed.username and parsed.password),
    }


def build_postgres_config(url, var_name='DATABASE_URL'):
    """
    Parse a PostgreSQL URL for Django ORM with serverless NeonDB defaults:
    CONN_MAX_AGE=0, CONN_HEALTH_CHECKS=True, sslmode=require.
    """
    inspect_postgres_url(url, var_name=var_name)
    cfg = dj_database_url.parse(
        url.strip(),
        conn_max_age=0,
        conn_health_checks=True,
        ssl_require=True,
    )
    options = dict(cfg.get('OPTIONS') or {})
    options.setdefault('sslmode', 'require')
    cfg['OPTIONS'] = options
    cfg['CONN_MAX_AGE'] = 0
    cfg['CONN_HEALTH_CHECKS'] = True
    return cfg


def build_sqlite_fallback(base_dir):
    """Explicit local-only SQLite fallback (used only in local dev or isolated tests)."""
    return {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': base_dir / 'db.sqlite3',
    }
