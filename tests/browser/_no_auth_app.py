"""Test-only entrypoint for the no-auth-leak browser test.

``api/config.py`` calls ``load_dotenv(dotenv_path=..., override=True)``, which
means a subprocess cannot disable the ``LIGHTON_API_KEY`` fallback by clearing
the env var alone — the project's ``.env`` file unconditionally overrides any
empty value passed by the parent process.

This shim imports the FastAPI app, then forcibly empties ``settings.lighton_api_key``
in the in-process module state. ``get_paradigm_api_key`` reads ``settings.lighton_api_key``
on every request, so clearing it after import is enough to exercise the
no-fallback auth gate without touching the user's ``.env`` file.

Used only by ``tests/browser/conftest.py::backend_without_auth`` — never
imported by production code.
"""
from api.main import app  # noqa: F401  (re-exported for uvicorn)
from api.config import settings

settings.lighton_api_key = ""
