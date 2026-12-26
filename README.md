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

## Coolify / VPS Deployment (Railpack / Procfile, No Docker)

This repository deploys cleanly without a `Dockerfile` using [start.sh](start.sh), [Procfile](Procfile), and `config/wsgi.py` (`DJANGO_SETTINGS_MODULE=config.settings.production`):

- **Coolify Build Pack:** Railpack (or Nixpacks / Buildpacks reading `Procfile`)
- **Coolify Start Command:**
  ```text
  sh start.sh
  ```
  *(Matches [Procfile](Procfile): `web: sh start.sh`.)*
- **What `start.sh` does cleanly on every container boot:**
  1. Defaults `DJANGO_SETTINGS_MODULE` to `config.settings.production` unless already set.
  2. Creates `${STATIC_ROOT:-/app/staticfiles}` and runs `python manage.py collectstatic --noinput` before Gunicorn starts so `/app/staticfiles/` and `staticfiles.json` are never lost across redeploys. *(Set `FORCE_COLLECTSTATIC=false` to skip rebuilding when `staticfiles.json` already exists.)*
  3. Runs `python manage.py migrate --noinput` once prior to worker fork (under `flock` when available) when `RUN_MIGRATIONS=true` (set `RUN_MIGRATIONS=false` when running multi-replica nodes with a separate release job).
  4. Starts `exec gunicorn config.wsgi:application --bind 0.0.0.0:${PORT:-8000}` with configurable `GUNICORN_WORKERS`, `GUNICORN_THREADS`, and `GUNICORN_TIMEOUT`.
- **Static Files & Reverse Proxy:** `STATIC_URL = '/static/'`, `STATIC_ROOT` defaults to `/app/staticfiles` on Linux containers, WhiteNoise uses `CompressedManifestStaticFilesStorage` (`WHITENOISE_KEEP_ONLY_HASHED_FILES = False` so unhashed Service Worker assets stay reachable), and `SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')` handles Traefik / Coolify / Render TLS termination. Set `ALLOWED_HOSTS` and `CSRF_TRUSTED_ORIGINS` (e.g. `https://life.applytrackai.in`).

---

## Environment Variables

| Variable | Required in Prod | Purpose |
|---|---|---|
| `SECRET_KEY` | Yes | Django cryptographic signing key (non-default required in prod) |
| `DEBUG` | No (`False` in prod) | Controlled by settings module (`production.py` forces `False`) |
| `ALLOWED_HOSTS` | Recommended | Comma-separated allowed hostnames |
| `CSRF_TRUSTED_ORIGINS` | Recommended | Comma-separated `https://` origins for reverse-proxy CSRF checks |
| `SECURE_SSL_REDIRECT` | No (default `True`) | Redirect HTTP requests to HTTPS behind proxy |
| `ALLOW_PUBLIC_SIGNUP` | No (default `true`) | Allow self-service user registration at `/accounts/register/` |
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
