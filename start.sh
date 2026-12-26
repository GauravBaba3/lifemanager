#!/bin/sh
set -eu

export DJANGO_SETTINGS_MODULE="${DJANGO_SETTINGS_MODULE:-config.settings.production}"

if command -v python >/dev/null 2>&1; then
  PY_BIN="python"
else
  PY_BIN="python3"
fi

STATIC_DIR="${STATIC_ROOT:-/app/staticfiles}"
mkdir -p "$STATIC_DIR"

# Guarantee collected WhiteNoise static files exist before Gunicorn forks workers
if [ ! -f "$STATIC_DIR/staticfiles.json" ] || [ "${FORCE_COLLECTSTATIC:-true}" = "true" ]; then
  "$PY_BIN" manage.py collectstatic --noinput
fi

# Run schema migrations once before worker processes fork
if [ "${RUN_MIGRATIONS:-true}" = "true" ]; then
  if command -v flock >/dev/null 2>&1; then
    flock /tmp/lifemanager-migrate.lock "$PY_BIN" manage.py migrate --noinput
  else
    "$PY_BIN" manage.py migrate --noinput
  fi
fi

exec gunicorn config.wsgi:application \
  --bind "0.0.0.0:${PORT:-8000}" \
  --workers "${GUNICORN_WORKERS:-2}" \
  --threads "${GUNICORN_THREADS:-2}" \
  --timeout "${GUNICORN_TIMEOUT:-120}"
