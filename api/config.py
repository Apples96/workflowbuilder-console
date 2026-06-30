"""
Application Configuration Settings

Loads environment variables from .env and provides defaults for all
configurable parameters (API keys, server settings, LLM config).
"""

import logging
import os
import sys
from pathlib import Path
from dotenv import load_dotenv

# Find .env file in project root (parent directory of api/)
env_path = Path(__file__).parent.parent / ".env"

# Load environment variables from .env file
# override=True ensures .env file values take precedence
load_dotenv(dotenv_path=env_path, override=True)


class Settings:
    """
    Application settings configuration class.

    Loads configuration from environment variables and provides validation.
    All settings have sensible defaults and can be overridden via environment variables.
    """

    def __init__(self):
        # Core API keys - required for operation
        self.anthropic_api_key: str = os.getenv("ANTHROPIC_API_KEY", "")
        self.lighton_api_key: str = os.getenv("LIGHTON_API_KEY", "")

        # Server configuration
        self.debug: bool = os.getenv("DEBUG", "false").lower() == "true"
        self.host: str = os.getenv("HOST", "0.0.0.0")
        self.port: int = int(os.getenv("PORT", "8000"))

        # Environment detection (Vercel sets VERCEL=1)
        self.is_vercel: bool = os.getenv("VERCEL", "").lower() in ["1", "true"]

        # Operator opt-out for the deployed-app export endpoint. Until the
        # builder enforces per-user ownership on saved workflows, this is
        # a coarse off-switch for shared/multi-user deployments where
        # leaking another user's workflow source via export would matter.
        self.disable_export_deployed_app: bool = os.getenv(
            "DISABLE_EXPORT_DEPLOYED_APP", ""
        ).lower() in ["1", "true"]

        # Public base URL of the running server (e.g. https://workflowbuilder.onrender.com).
        # Used to build absolute MCP server URLs we hand back to the user when they deploy
        # a workflow as an MCP server. Falls back to request.base_url when unset.
        self.public_base_url: str = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")

        # Trusted reverse proxies whose X-Forwarded-For header we'll honor when
        # extracting the client IP for rate-limit keying. Comma-separated list
        # of CIDR blocks (e.g. ``10.0.0.0/8,172.16.0.0/12``). Empty / unset =>
        # XFF is ignored and we use the raw ASGI peer address. Without this
        # guard, a network-visible deployment lets unauth callers spoof XFF to
        # rotate the IP dimension of the rate-limit bucket key.
        self.wb_trusted_proxy_cidrs: str = os.getenv("WB_TRUSTED_PROXY_CIDRS", "")

        # LightOn Paradigm API settings. Override via LIGHTON_BASE_URL /
        # LIGHTON_V3_BASE_URL env vars to target pre-prod or staging.
        self.lighton_base_url: str = os.getenv(
            "LIGHTON_BASE_URL", "https://paradigm.lighton.ai"
        )
        self.lighton_v3_base_url: str = os.getenv(
            "LIGHTON_V3_BASE_URL", self.lighton_base_url
        )
        self.lighton_v3_agent_endpoint: str = "/api/v3/threads/turns"
        # 0 means: omit from the v3 payload entirely so Paradigm uses the
        # default agent for the company associated with LIGHTON_API_KEY. Per
        # https://docs.lighton.ai/api-reference-v3/threads/create-a-conversation-thread,
        # "If no agent_id nor chat_setting_id is provided, the default agent
        # for the company is used." This removes the prod-specific hardcoded
        # 160 (which doesn't exist on pre-prod and would 400).
        self.lighton_chat_setting_id: int = int(
            os.getenv("LIGHTON_CHAT_SETTING_ID", "0")
        )
        self.lighton_agent_id: int = int(os.getenv("LIGHTON_AGENT_ID", "0"))
        # Target workspace for file uploads (POST /api/v3/files requires a
        # workspace_id). 0/unset means: auto-discover the caller's *personal*
        # workspace at upload time. The old v2 upload path defaulted to the
        # *company* workspace, which 403s for users without company-workspace
        # write rights — auto-discovering the personal workspace avoids that.
        # Set LIGHTON_WORKSPACE_ID to pin a shared/service-account workspace.
        self.lighton_workspace_id: int = int(os.getenv("LIGHTON_WORKSPACE_ID", "0"))
        self.paradigm_model: str = os.getenv("PARADIGM_MODEL", "alfred-ft5")
        self.paradigm_timeout: int = int(os.getenv("PARADIGM_TIMEOUT", "300"))

        # Workflow execution settings
        self.max_cell_execution_time: int = int(
            os.getenv("MAX_CELL_EXECUTION_TIME", "600")
        )
        self.max_retry_attempts: int = int(os.getenv("MAX_RETRY_ATTEMPTS", "5"))
        self.max_evaluation_retries: int = int(os.getenv("MAX_EVALUATION_RETRIES", "5"))
        self.min_evaluation_score_to_proceed: float = float(
            os.getenv("MIN_EVALUATION_SCORE_TO_PROCEED", "0.6")
        )
        self.eval_output_max_chars: int = int(
            os.getenv("EVAL_OUTPUT_MAX_CHARS", "4000")
        )

        # Bug reporter — GitLab integration.
        # Token kept server-side; never exposed to the browser. Required for
        # the /api/bug-report endpoint; absent means 503 from that endpoint.
        self.gitlab_token: str = os.getenv("GITLAB_TOKEN", "")
        self.gitlab_project_path: str = os.getenv(
            "GITLAB_PROJECT_PATH", "paradigm/usescases/workflowbuilder"
        )
        self.gitlab_base_url: str = os.getenv(
            "GITLAB_BASE_URL", "https://gitlab.lighton.ai"
        ).rstrip("/")

        # LLM Configuration (Anthropic)
        self.anthropic_model: str = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-6")
        # 300s covers the slow path: a 16k-token cell or plan emission on
        # Sonnet 4.6 can legitimately take 2–3 min. Set on the shared Anthropic
        # client (see clients/anthropic_factory.py); no per-call override
        # needed — every site uses messages.create() non-streaming with
        # max_tokens ≤ 16000, which is bounded by this number.
        self.anthropic_timeout: float = float(os.getenv("ANTHROPIC_TIMEOUT", "300"))
        self.anthropic_max_tokens_cell: int = int(
            os.getenv("ANTHROPIC_MAX_TOKENS_CELL", "16000")
        )
        self.anthropic_max_tokens_plan: int = int(
            os.getenv("ANTHROPIC_MAX_TOKENS_PLAN", "16000")
        )

    def validate(self) -> None:
        """
        Validate that required settings are present.

        Only ANTHROPIC_API_KEY is required server-side (paid by LightOn).
        LIGHTON_API_KEY is optional here — users provide their own via the frontend.

        Raises:
            ValueError: If ANTHROPIC_API_KEY is missing
        """
        if not self.anthropic_api_key:
            raise ValueError("ANTHROPIC_API_KEY is required")


# Global settings instance - used throughout the application
settings = Settings()

_startup_logger = logging.getLogger(__name__)


def validate_startup_env(settings_obj: Settings) -> None:
    """Validate env vars at container boot. Exit cleanly on hard-required misses.

    Hard-required:
        ANTHROPIC_API_KEY — the server-side LLM key. Without it nothing works.

    Soft-required (warn-only):
        LIGHTON_API_KEY — the server-side Paradigm fallback. Users can supply
        their own from the frontend via X-Paradigm-Api-Key, so an empty value
        is degraded mode, not broken.

    On hard-required miss: prints a single human-readable block to stderr and
    calls sys.exit(1). No traceback. This is what an operator sees in
    `docker logs` after a misconfigured `docker run`.
    """
    # .strip(): a whitespace-only env var (e.g., ANTHROPIC_API_KEY="  ") is
    # operator error, indistinguishable from "unset" — treat it the same.
    if not settings_obj.anthropic_api_key.strip():
        sys.stderr.write(
            "FATAL: required env var ANTHROPIC_API_KEY not set.\n"
            "Set it before starting the container, e.g.:\n"
            "  docker run --env-file .env wfb-dev:test\n"
            "See .env.example for the full list.\n"
        )
        sys.exit(1)

    if not settings_obj.lighton_api_key.strip():
        _startup_logger.warning(
            "LIGHTON_API_KEY not set on the server. Per-request paths still "
            "work if callers supply X-Paradigm-Api-Key; server-side fallback "
            "is disabled."
        )
