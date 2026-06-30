#!/bin/bash
# Host-side preflight before `make up`. Pure POSIX shell — no Python,
# no Django, no Docker dependency. Catches the most common operator
# footguns in ~1s so they don't have to wait for a docker build +
# Postgres warmup + migrate cycle just to find out their env file is
# wrong.
#
# Full validation (common-password list, user-attribute similarity,
# etc.) still happens server-side in the `web-init` container via
# Django's validate_password — this script is the fast outer layer.
set -e

ENV_FILE="${1:-docker-api.env}"

die() {
    title="$1"
    shift
    printf '\n'
    printf '================================================================\n'
    printf 'ERROR: %s\n' "$title"
    printf '================================================================\n'
    if [ "$#" -gt 0 ]; then
        printf '\n'
        for line in "$@"; do
            printf '%s\n' "$line"
        done
    fi
    printf '\n'
    exit 1
}

if [ ! -f "$ENV_FILE" ]; then
    die "$ENV_FILE not found." \
        "Copy the example and fill in your values:" \
        "  cp docker-api.env.example $ENV_FILE" \
        "  \$EDITOR $ENV_FILE" \
        "Then run 'make up' again."
fi

# Read the *last* assignment of $1 from the env file. Strips trailing
# CR (Windows line endings) but otherwise leaves the value verbatim,
# matching docker compose's env-file semantics (no quote stripping, no
# escape sequences).
get_var() {
    grep -E "^$1=" "$ENV_FILE" | tail -1 | cut -d= -f2- | tr -d '\r'
}

# Required vars that must be non-empty for the stack to boot at all.
# DJANGO_SUPERUSER_PASSWORD is checked separately below so we can give
# password-specific recovery advice on failure.
for var in SECRET_KEY POSTGRES_PASSWORD DB_PASSWORD PARADIGM_API_KEY; do
    value="$(get_var "$var")"
    if [ -z "$value" ]; then
        die "$var is empty in $ENV_FILE." \
            "Open $ENV_FILE in your editor and set $var to a real value." \
            "(See the comment block above $var in docker-api.env.example.)"
    fi
done

# DJANGO_SUPERUSER_PASSWORD: empty → block. Then the cheap checks
# mirroring Django's MinimumLengthValidator (12 chars) and
# NumericPasswordValidator (refuse all-digit). The common-password list
# and user-attribute similarity check happen in web-init.
password="$(get_var DJANGO_SUPERUSER_PASSWORD)"
if [ -z "$password" ]; then
    die "DJANGO_SUPERUSER_PASSWORD is empty in $ENV_FILE." \
        "Generate a strong one and set it:" \
        '  python3 -c "import secrets; print(secrets.token_urlsafe(16))"' \
        "Then edit $ENV_FILE, set DJANGO_SUPERUSER_PASSWORD=<that value>," \
        "and run 'make up' again."
fi

pw_len="${#password}"
if [ "$pw_len" -lt 12 ]; then
    die "DJANGO_SUPERUSER_PASSWORD is too short (${pw_len} chars, minimum 12)." \
        "Django's password validators require at least 12 characters." \
        "Generate a strong one:" \
        '  python3 -c "import secrets; print(secrets.token_urlsafe(16))"' \
        "Then set DJANGO_SUPERUSER_PASSWORD in $ENV_FILE and run 'make up' again."
fi

if printf '%s' "$password" | grep -qE '^[0-9]+$'; then
    die "DJANGO_SUPERUSER_PASSWORD is entirely numeric." \
        "Django refuses purely numeric passwords (NumericPasswordValidator)." \
        "Generate a strong one:" \
        '  python3 -c "import secrets; print(secrets.token_urlsafe(16))"' \
        "Then set DJANGO_SUPERUSER_PASSWORD in $ENV_FILE and run 'make up' again."
fi

printf 'docker-api.env preflight passed.\n'
