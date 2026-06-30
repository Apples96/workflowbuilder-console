"""Env loader, ported from LBPAM.

Supports a single source of truth across local dev, Docker, and CI:

- ``DOCKER=1`` in the env → read all settings from process env vars
  (uppercase). Used in both compose files.
- otherwise → read from ``.env.json`` (default) or ``.env.<CONF>.json``
  if ``CONF`` is set. Used for bare-metal local dev.

The two surfaces share the ``env.get(name, default, cast)`` API so the
rest of the project does not care which mode is active.
"""

import json
import os


def get_env_file():
    conf = os.environ.get("CONF", "")
    file_ = ".env.json"
    if conf:
        file_ = f".env.{conf}.json"
    return file_


class BaseEnv:
    LIST = 1
    INT = 2
    STR = 3
    BOOL = 4
    FLOAT = 5


class DockerEnv(BaseEnv):
    """Docker / production: read uppercase env vars off ``os.environ``."""

    def __init__(self):
        self.env_file = "Docker"

    def get(self, name, default=None, cast=None):
        value = os.environ.get(name.upper())
        if value is None:
            return default
        if cast == BaseEnv.LIST:
            return [v.strip() for v in value.split(",") if v.strip()]
        if cast == BaseEnv.INT:
            return int(value)
        if cast == BaseEnv.FLOAT:
            return float(value)
        if cast == BaseEnv.STR:
            return str(value)
        if cast == BaseEnv.BOOL:
            return value == "1"
        return value


class JsonEnv(BaseEnv):
    """Local dev: read all settings from a JSON file in BASE_DIR."""

    def __init__(self):
        env_file_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.env_file = get_env_file()
        path = os.path.join(env_file_dir, self.env_file)
        # Tolerate a missing .env.json so `python manage.py check` works in CI
        # without forcing every contributor to create one. Defaults will still
        # apply via `env.get(name, default, ...)`.
        if os.path.exists(path):
            with open(path, "r") as f:
                self.creds = json.loads(f.read())
        else:
            self.creds = {}

    def get(self, name, default=None, cast=None):
        if name not in self.creds:
            return default
        value = self.creds[name]
        # JSON has native types so usually no coercion is needed. The casts
        # below mirror DockerEnv so a string "4" in .env.json still produces
        # an int when env.INT is requested — keeps the two surfaces fungible.
        if cast == BaseEnv.LIST:
            if isinstance(value, list):
                return value
            return [v.strip() for v in str(value).split(",") if v.strip()]
        if cast == BaseEnv.INT:
            return int(value)
        if cast == BaseEnv.FLOAT:
            return float(value)
        if cast == BaseEnv.STR:
            return str(value)
        if cast == BaseEnv.BOOL:
            if isinstance(value, bool):
                return value
            return str(value) == "1"
        return value


def get_credentials():
    if os.environ.get("DOCKER") == "1":
        return DockerEnv()
    return JsonEnv()


env = get_credentials()
