"""Bootstrap helper invoked by bootstrap.sh after migrate + collectstatic.

Behaviour (see docs/superpowers/specs/2026-05-07-simpler-deployment-onboarding-design.md):

  1. If a user with username == DJANGO_SUPERUSER_USERNAME exists,
     skip silently. Exit 0. (Re-deploy idempotency.)
  2. Else if DJANGO_SUPERUSER_PASSWORD is empty, exit 1 with a
     two-path error pointing at the env file or `manage.py
     createsuperuser`.
  3. Else run validate_password against the password; on
     ValidationError exit 1 with each message on its own line.
  4. Else create the superuser non-interactively. Exit 0.

Existence check is keyed on username (not is_superuser) so a
pre-existing non-superuser collision skips silently rather than
crashing on createsuperuser's unique-constraint check.

When this script exits non-zero from the `web-init` compose service,
docker compose's `service_completed_successfully` gate prevents `web`
from ever starting — no crash loop, the error stays at the bottom of
`make up` output for the operator to read.
"""

from __future__ import annotations

import os
import sys

import django
from django.conf import settings  # noqa: F401  (forces settings load via DJANGO_SETTINGS_MODULE)


_BANNER = "=" * 64


def _print_block(*lines: str) -> None:
    """Emit a banner-wrapped multi-line error on stderr.

    A single visible block beats a long stack of indented bullet points
    when the message has to survive interleaved compose logs from four
    other services.
    """
    print("", file=sys.stderr)
    print(_BANNER, file=sys.stderr)
    for line in lines:
        print(line, file=sys.stderr)
    print(_BANNER, file=sys.stderr)
    print("", file=sys.stderr)


def main() -> int:
    django.setup()

    from django.contrib.auth import get_user_model
    from django.contrib.auth.password_validation import validate_password
    from django.core.exceptions import ValidationError

    # Fall back to "admin" when the env var is empty so an existing
    # deployment doesn't restart-loop after re-export if the operator
    # ever cleared DJANGO_SUPERUSER_USERNAME from their docker-api.env
    # (the value the example file ships, and what existing admins are
    # named, is "admin"). Any non-empty value wins over the default.
    username = os.environ.get("DJANGO_SUPERUSER_USERNAME") or "admin"
    email = os.environ.get("DJANGO_SUPERUSER_EMAIL", "")
    password = os.environ.get("DJANGO_SUPERUSER_PASSWORD", "")

    User = get_user_model()
    if User.objects.filter(username=username).exists():
        # Steady state: re-deploys are idempotent. Don't touch the existing
        # user even if the env file's password is set or has changed.
        return 0

    if not password:
        _print_block(
            f"ERROR: No user named '{username}' exists and "
            "DJANGO_SUPERUSER_PASSWORD is empty.",
            "",
            "To fix this, choose one path:",
            "  1. Set DJANGO_SUPERUSER_PASSWORD in docker-api.env, then:",
            "       make down && make up",
            "  2. Or create the superuser interactively:",
            "       docker compose run --rm web python manage.py createsuperuser",
        )
        return 1

    try:
        # Pass an unsaved candidate user so UserAttributeSimilarityValidator
        # actually fires — without a user, that validator returns immediately
        # and silently skips the username/email-similarity check the env
        # example and README both promise is enforced.
        candidate = User(username=username, email=email)
        validate_password(password, user=candidate)
    except ValidationError as exc:
        lines = [
            "ERROR: DJANGO_SUPERUSER_PASSWORD failed Django's password validators:",
            "",
        ]
        lines.extend(f"  - {msg}" for msg in exc.messages)
        lines.extend(
            [
                "",
                "To fix this:",
                "  1. Generate a strong password (no need to memorise it — Django",
                "     hashes it; you can reset later from the admin):",
                '       python3 -c "import secrets; print(secrets.token_urlsafe(16))"',
                "  2. Edit docker-api.env and set DJANGO_SUPERUSER_PASSWORD to that value.",
                "  3. Restart the stack:",
                "       make down && make up",
            ]
        )
        _print_block(*lines)
        return 1

    User.objects.create_superuser(username=username, email=email, password=password)
    print(f"Created superuser '{username}'.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
