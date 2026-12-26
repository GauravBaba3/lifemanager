# LifeManager — Personal Life Management System

A server-rendered Django 5.2 LTS workspace for managing daily routines, tasks, habits, goals, time tracking, notes, journal reflections, finance, study schedules, ideas, events/reminders, private documents (Cloudinary Vault), customizable dashboard widgets, unified multi-module calendar views, and PWA/offline capabilities.

## Tech Stack

- **Backend:** Python 3.11, Django 5.2.19 LTS, Gunicorn (`Procfile`), WhiteNoise (`CompressedManifestStaticFilesStorage`)
- **Database:** PostgreSQL / NeonDB via `dj-database-url` and `psycopg2-binary` (local SQLite fallback in development)
- **Storage & Push:** Cloudinary Python SDK (`cloudinary==1.47.0`), Pillow, `pywebpush==2.5.0`
- **Frontend:** Server-rendered Django Templates, Vanilla CSS (self-hosted Newsreader / IBM Plex Sans / IBM Plex Mono), Vanilla ES6 JS, PWA Service Worker (`static/js/sw.js`) & IndexedDB offline queue

> **Feature Gates:** `apps/steps/` currently contains only the Milestone 1 sensor calibration prototype (`/steps/prototype/`) pending physical smartphone testing. Closed-browser Web Push delivery requires setting `VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY`, `VAPID_SUBJECT`, `INTERNAL_CRON_TOKEN`, HTTPS, and an external HTTP scheduler.

---

## Local Development Setup

1. Install dependencies (Python 3.11 recommended):
   ```powershell
   py -3.11 -m pip install -r requirements.txt
   ```
2. Copy placeholders and configure local secrets:
   ```powershell
   Copy-Item .env.example .env
   ```
3. **Windows Application Control (`psycopg2` DLL) Workaround:**
   If Windows Smart App Control blocks `psycopg2._psycopg` while `.env` defines `DATABASE_URL`, force local SQLite fallback in your current PowerShell session:
   ```powershell
   $env:DATABASE_URL = " "
   py -3.11 manage.py migrate
   py -3.11 manage.py check_runtime_env
   py -3.11 manage.py runserver 127.0.0.1:8000 --noreload
   ```
   *(Automated tests isolate automatically to in-memory SQLite under `py -3.11 manage.py test`.)*

---

## Coolify / VPS Deployment (Procfile, No Docker)

This repository deploys directly via Nixpacks/Buildpacks using [Procfile](Procfile) and `config/wsgi.py` (`DJANGO_SETTINGS_MODULE=config.settings.production`):

- **Build command:**
  ```bash
  pip install -r requirements.txt
  python manage.py collectstatic --noinput --settings=config.settings.production
  ```
- **Pre-start / Release command:**
  ```bash
  python manage.py migrate --noinput --settings=config.settings.production
  ```
- **Start command ([Procfile](Procfile)):**
  ```text
  web: gunicorn config.wsgi:application --bind 0.0.0.0:$PORT --workers 2 --threads 2 --timeout 120
  ```
- **Reverse Proxy Note:** `SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')` is configured in [config/settings/production.py](config/settings/production.py) for Coolify / Traefik / Render TLS termination. Set `CSRF_TRUSTED_ORIGINS` with full `https://` origin URLs (comma-separated).

---

## Environment Variables

| Variable | Required in Prod | Purpose |
|---|---|---|
| `SECRET_KEY` | Yes | Django cryptographic signing key (non-default required in prod) |
| `DEBUG` | No (`False` in prod) | Controlled by settings module (`production.py` forces `False`) |
| `ALLOWED_HOSTS` | Recommended | Comma-separated allowed hostnames |
| `CSRF_TRUSTED_ORIGINS` | Recommended | Comma-separated `https://` origins for reverse-proxy CSRF checks |
| `SECURE_SSL_REDIRECT` | No (default `True`) | Redirect HTTP requests to HTTPS behind proxy |
| `DATABASE_URL` | Yes | PostgreSQL / NeonDB connection string (`sslmode=require`) |
| `DIRECT_DATABASE_URL` | No | Optional unpooled Postgres URL used during `manage.py migrate` |
| `TEST_DATABASE_URL` | Only for CI prod tests | Isolated Postgres DB required if running `test` with `production.py` |
| `CLOUDINARY_URL` | If using Vault | Backend-only `cloudinary://API_KEY:API_SECRET@CLOUD_NAME` |
| `VAPID_PUBLIC_KEY` | If using Web Push | Base64url VAPID public key exposed to Notification Center |
| `VAPID_PRIVATE_KEY` | If using Web Push | Backend-only Base64url VAPID private signing key |
| `VAPID_SUBJECT` | If using Web Push | `mailto:<contact-email>` or `https://<domain>` (`check_runtime_env` warns if blank) |
| `INTERNAL_CRON_TOKEN` | If using cron push | Bearer / `X-Cron-Token` secret authenticating reminder dispatch webhooks |

---

## Scheduled Reminder & Maintenance Jobs

Trigger idempotent reminder evaluation and configured Web Push delivery from an external cron runner (e.g., every 1–5 minutes) or VPS cron:

```bash
curl -X POST https://your-domain.com/events/api/internal/dispatch-reminders/ \
  -H "Authorization: Bearer $INTERNAL_CRON_TOKEN"
```

CLI equivalents:
```bash
python manage.py check_runtime_env
python manage.py process_due_reminders --push
python manage.py purge_recycle_bin
python manage.py retry_cloudinary_deletions
```

---

## Testing & Verification

Run the test suite (isolated in-memory SQLite, zero production writes):
```powershell
py -3.11 manage.py test -v 2
```
