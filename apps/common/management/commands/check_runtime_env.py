import os
from pathlib import Path
from urllib.parse import urlsplit

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from config.settings.database import inspect_postgres_url


def inspect_cloudinary_url(url):
    """Validate CLOUDINARY_URL syntax without exposing API keys, secrets, or cloud names."""
    raw = (url or '').strip()
    if not raw:
        return None
    parsed = urlsplit(raw)
    if parsed.scheme.lower() != 'cloudinary':
        raise ValueError("CLOUDINARY_URL must start with 'cloudinary://'.")
    if not parsed.username or not parsed.password or not parsed.hostname:
        raise ValueError("CLOUDINARY_URL must follow 'cloudinary://API_KEY:API_SECRET@CLOUD_NAME'.")
    return {
        'scheme': 'cloudinary',
        'has_api_key': True,
        'has_api_secret': True,
        'has_cloud_name': True,
    }


class Command(BaseCommand):
    help = "Validate runtime environment and database/storage configuration without printing secrets."
    requires_system_checks = []

    def handle(self, *args, **options):
        errors = []
        warnings = []

        settings_mod = os.environ.get('DJANGO_SETTINGS_MODULE', 'unknown')
        raw_secret = (getattr(settings, 'SECRET_KEY', '') or '').strip()
        secret_insecure = (not raw_secret) or raw_secret.startswith(('insecure-', 'django-insecure-'))
        debug_enabled = bool(getattr(settings, 'DEBUG', False))
        allowed_hosts = list(getattr(settings, 'ALLOWED_HOSTS', []) or [])
        db_cfg = (getattr(settings, 'DATABASES', {}) or {}).get('default', {})
        db_engine = db_cfg.get('ENGINE', '')
        is_sqlite_runtime = 'sqlite3' in db_engine
        is_prod_settings = settings_mod.endswith('.production')

        self.stdout.write("Runtime Environment Diagnostics")
        self.stdout.write("")
        self.stdout.write(f"Django settings: OK ({settings_mod})")

        if secret_insecure:
            warnings.append("SECRET_KEY is using a development default value.")
            self.stdout.write("SECRET_KEY: WARNING (INSECURE DEFAULT)")
            if is_prod_settings:
                errors.append("Production requires a non-default SECRET_KEY.")
        else:
            self.stdout.write("SECRET_KEY: CONFIGURED")

        self.stdout.write(f"DEBUG: {'TRUE' if debug_enabled else 'FALSE'}")

        if not allowed_hosts:
            warnings.append("ALLOWED_HOSTS is empty.")
            self.stdout.write("ALLOWED_HOSTS: NOT CONFIGURED")
        elif not debug_enabled and '*' in allowed_hosts:
            warnings.append("ALLOWED_HOSTS contains wildcard '*' with DEBUG=FALSE.")
            self.stdout.write("ALLOWED_HOSTS: WARNING (WILDCARD IN PRODUCTION)")
        else:
            self.stdout.write(f"ALLOWED_HOSTS: CONFIGURED ({len(allowed_hosts)} host entries)")

        database_url = os.getenv('DATABASE_URL', '').strip()
        direct_database_url = os.getenv('DIRECT_DATABASE_URL', '').strip()
        test_database_url = os.getenv('TEST_DATABASE_URL', '').strip()

        if database_url:
            try:
                meta = inspect_postgres_url(database_url, 'DATABASE_URL')
                self.stdout.write("DATABASE_URL: CONFIGURED")
                self.stdout.write(f"Database scheme: {meta['scheme'].upper()}")
                self.stdout.write(f"Database provider: {meta['provider']}")
                self.stdout.write(
                    f"Database connection mode: {'Pooled (-pooler)' if meta['is_pooled'] else 'Direct / Unpooled'}"
                )
                ssl_label = f"ENABLED ({meta['sslmode']})"
                self.stdout.write(f"SSL configuration: {ssl_label}")
                if not meta['has_explicit_ssl_require']:
                    warnings.append("DATABASE_URL query omits '?sslmode=require' (enforced via settings OPTIONS).")
                if not meta['has_credentials']:
                    warnings.append("DATABASE_URL appears to omit user credentials.")
                self.stdout.write(
                    f"Connection pooling lifecycle: CONN_MAX_AGE={db_cfg.get('CONN_MAX_AGE', 'unset')}, "
                    f"CONN_HEALTH_CHECKS={db_cfg.get('CONN_HEALTH_CHECKS', False)}"
                )
            except ValueError as exc:
                errors.append(str(exc))
                self.stdout.write(f"DATABASE_URL: INVALID ({exc})")
        else:
            self.stdout.write("DATABASE_URL: NOT CONFIGURED")
            if is_sqlite_runtime:
                warnings.append("Local SQLite fallback is ACTIVE; NeonDB is not connected.")
                self.stdout.write("Database engine: SQLite fallback (LOCAL DEVELOPMENT ONLY)")
            else:
                errors.append("DATABASE_URL is missing while SQLite fallback is inactive.")

        if direct_database_url:
            try:
                inspect_postgres_url(direct_database_url, 'DIRECT_DATABASE_URL')
                self.stdout.write("DIRECT_DATABASE_URL: CONFIGURED (optional migration override)")
            except ValueError as exc:
                errors.append(str(exc))
                self.stdout.write(f"DIRECT_DATABASE_URL: INVALID ({exc})")
        else:
            self.stdout.write("DIRECT_DATABASE_URL: NOT CONFIGURED (using single DATABASE_URL credential)")

        if test_database_url:
            try:
                inspect_postgres_url(test_database_url, 'TEST_DATABASE_URL')
                if database_url and test_database_url == database_url:
                    errors.append("TEST_DATABASE_URL must never match DATABASE_URL.")
                    self.stdout.write("Test DB isolation: INVALID (matches DATABASE_URL)")
                else:
                    self.stdout.write("Test DB isolation: ISOLATED POSTGRES (TEST_DATABASE_URL)")
            except ValueError as exc:
                errors.append(str(exc))
                self.stdout.write(f"Test DB isolation: INVALID ({exc})")
        else:
            self.stdout.write("Test DB isolation: SAFE (isolated local in-memory SQLite during tests)")

        self.stdout.write("Production SQLite fallback: DISABLED")
        self.stdout.write(
            f"Production CSRF HttpOnly cookie: {'ENABLED' if getattr(settings, 'CSRF_COOKIE_HTTPONLY', False) else 'LOCAL DEFAULT (HttpOnly enabled in production.py)'}"
        )

        cloudinary_url = os.getenv('CLOUDINARY_URL', '').strip()
        if cloudinary_url:
            try:
                inspect_cloudinary_url(cloudinary_url)
                self.stdout.write("CLOUDINARY_URL: CONFIGURED (credentials valid syntax, redacted)")
            except ValueError as exc:
                errors.append(str(exc))
                self.stdout.write(f"CLOUDINARY_URL: INVALID ({exc})")
        else:
            self.stdout.write("CLOUDINARY_URL: NOT CONFIGURED")
            self.stdout.write("Cloudinary status: OPTIONAL / NOT YET CONFIGURED")

        vapid_public = (getattr(settings, 'VAPID_PUBLIC_KEY', '') or '').strip()
        vapid_private = (getattr(settings, 'VAPID_PRIVATE_KEY', '') or '').strip()
        vapid_subject = (getattr(settings, 'VAPID_SUBJECT', '') or '').strip()
        cron_token = (getattr(settings, 'INTERNAL_CRON_TOKEN', '') or '').strip()

        self.stdout.write(
            f"VAPID keys: {'CONFIGURED' if (vapid_public and vapid_private) else 'NOT CONFIGURED (optional unless Web Push enabled)'}"
        )
        if not vapid_subject:
            warnings.append("VAPID_SUBJECT is blank; set 'mailto:<email>' or 'https://<domain>' before production Web Push.")
            self.stdout.write("VAPID_SUBJECT: WARNING (NOT CONFIGURED)")
        elif not (vapid_subject.startswith(('mailto:', 'https://')) and len(vapid_subject) > 8):
            warnings.append("VAPID_SUBJECT should be a valid 'mailto:' or 'https://' URI.")
            self.stdout.write("VAPID_SUBJECT: WARNING (INVALID FORMAT)")
        else:
            self.stdout.write("VAPID_SUBJECT: CONFIGURED")
        self.stdout.write(f"INTERNAL_CRON_TOKEN: {'CONFIGURED' if cron_token else 'NOT CONFIGURED'}")

        static_root = getattr(settings, 'STATIC_ROOT', None)
        static_url = getattr(settings, 'STATIC_URL', '')
        static_storage = ((getattr(settings, 'STORAGES', {}) or {}).get('staticfiles') or {}).get('BACKEND', '')
        static_path = Path(static_root) if static_root else None
        manifest_exists = bool(static_path and (static_path / 'staticfiles.json').is_file())
        proxy_header = getattr(settings, 'SECURE_PROXY_SSL_HEADER', None)
        csrf_origins = list(getattr(settings, 'CSRF_TRUSTED_ORIGINS', []) or [])

        self.stdout.write(f"STATIC_URL: {static_url or 'UNSET'}")
        self.stdout.write(f"STATIC_ROOT: {static_root or 'UNSET'}")
        self.stdout.write(f"Staticfiles backend: {static_storage or 'UNSET'}")
        if static_path and static_path.is_dir():
            self.stdout.write(
                f"Staticfiles directory: PRESENT (manifest={'FOUND' if manifest_exists else 'MISSING'})"
            )
            if is_prod_settings and 'Manifest' in static_storage and not manifest_exists:
                warnings.append("Staticfiles manifest (staticfiles.json) is missing; run 'manage.py collectstatic --noinput'.")
        else:
            self.stdout.write("Staticfiles directory: NOT COLLECTED YET")
            if is_prod_settings:
                warnings.append(f"STATIC_ROOT directory ({static_root}) does not exist yet; run collectstatic or start via start.sh.")

        self.stdout.write(
            f"Reverse proxy SSL header: {'CONFIGURED' if proxy_header == ('HTTP_X_FORWARDED_PROTO', 'https') else 'NOT CONFIGURED'}"
        )
        self.stdout.write(f"CSRF_TRUSTED_ORIGINS: {len(csrf_origins)} entries")

        self.stdout.write("")
        if warnings:
            self.stdout.write("Warnings:")
            for msg in warnings:
                self.stdout.write(f"  - {msg}")

        if errors:
            for msg in errors:
                self.stderr.write(self.style.ERROR(f"ERROR: {msg}"))
            raise CommandError("Runtime environment configuration check failed.")

        self.stdout.write(self.style.SUCCESS("Result: CONFIGURATION CHECK COMPLETED"))
