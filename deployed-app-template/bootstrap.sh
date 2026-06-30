#!/bin/bash
# One-shot init entrypoint for the `web-init` compose service. Waits for
# Postgres, runs migrations, collects static, and bootstraps the initial
# superuser via start_helper.py. The web service depends on this via
# `condition: service_completed_successfully`, so a non-zero exit here
# (e.g. an invalid DJANGO_SUPERUSER_PASSWORD) keeps web from ever
# starting — no crash loop, error stays at the bottom of `make up`.
set -e

DB_HOST=${DB_HOST:-db}
DB_PORT=${DB_PORT:-5432}
DB_USER=${DB_USER:-postgres}
DB_NAME=${DB_NAME:-app_db}

mkdir -p static media

echo "[web-init] Waiting for Postgres at ${DB_HOST}:${DB_PORT}..."
until pg_isready -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -d "$DB_NAME" >/dev/null 2>&1; do
    sleep 2
done
echo "[web-init] Postgres ready."

echo "[web-init] Applying migrations..."
python manage.py migrate --noinput

echo "[web-init] Collecting static files..."
python manage.py collectstatic --noinput

echo "[web-init] Running bootstrap helper..."
python start_helper.py

echo "[web-init] Bootstrap complete."
