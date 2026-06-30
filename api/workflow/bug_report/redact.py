"""Secret redaction for the bug-reporter payload.

Five classes of redaction, applied left-to-right:

1. Authorization headers: ``Bearer <token>`` → ``Bearer ***REDACTED***``.
2. Named-key patterns: ``<NAME>_API_KEY=<value>`` (and GITLAB_TOKEN=) →
   ``=***REDACTED***``.
3. Prefix-anchored token formats that are recognizable without a name —
   Anthropic (``sk-ant-…``), OpenAI-style (``sk-…``), GitLab PAT
   (``glpat-…``), AWS access key ID (``AKIA…``), and JWTs (``eyJ…``).
4. Generic ``api_key=<value>`` / ``token=…`` / ``secret=…`` patterns where
   the variable name appears in plain text.
5. Literal active-secret values longer than 8 chars passed via
   ``extra_secrets`` (the running server's own tokens + the caller's
   Paradigm key).

Operates recursively on dicts/lists; non-string leaves pass through
unchanged."""

import re
from typing import Any, Iterable

_REDACTED = "***REDACTED***"
_MIN_LITERAL_LEN = 8

_BEARER_RE = re.compile(r"(Bearer\s+)\S+", re.IGNORECASE)

_NAMED_KEY_RE = re.compile(
    r"((?:LIGHTON_API_KEY|ANTHROPIC_API_KEY|GITLAB_TOKEN|X-PARADIGM-API-KEY)"
    r"\s*[:=]\s*)\S+",
    re.IGNORECASE,
)

# Prefix-anchored: token formats whose first few characters are a stable
# vendor prefix. The minimum-length tails keep these from misfiring on
# short legitimate strings.
_PREFIX_RES = [
    re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}"),
    re.compile(r"glpat-[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"),
    # sk- but not sk-ant- (which has its own pattern above and would
    # otherwise match here too, with a less specific tail).
    # Allow hyphens/underscores in the body so ``sk-proj-…`` and other
    # multi-segment OpenAI-style keys are caught.
    re.compile(r"\bsk-(?!ant-)[A-Za-z0-9_-]{20,}"),
]

# Generic key/value: matches ``api_key=…``, ``api-key: …``, ``access_token=…``,
# ``auth_token: …``, ``secret_key=…``, ``secret=…``. Redacts only the value,
# leaving the key name intact for grep-ability.
_GENERIC_KV_RE = re.compile(
    r"(?i)((?:api[_-]?key|access[_-]?token|auth[_-]?token|secret[_-]?key|secret)"
    r"\s*[:=]\s*)\S{8,}",
)


def _redact_string(s: str, extra_secrets: Iterable[str]) -> str:
    s = _BEARER_RE.sub(r"\1" + _REDACTED, s)
    s = _NAMED_KEY_RE.sub(r"\1" + _REDACTED, s)
    for pat in _PREFIX_RES:
        s = pat.sub(_REDACTED, s)
    s = _GENERIC_KV_RE.sub(r"\1" + _REDACTED, s)
    for secret in extra_secrets:
        if secret and len(secret) >= _MIN_LITERAL_LEN:
            s = s.replace(secret, _REDACTED)
    return s


def redact(payload: Any, extra_secrets: Iterable[str]) -> Any:
    """Recursively redact strings inside ``payload``. Dicts and lists are
    rebuilt; scalars other than ``str`` pass through unchanged."""
    if isinstance(payload, str):
        return _redact_string(payload, extra_secrets)
    if isinstance(payload, dict):
        return {k: redact(v, extra_secrets) for k, v in payload.items()}
    if isinstance(payload, list):
        return [redact(v, extra_secrets) for v in payload]
    if isinstance(payload, tuple):
        return tuple(redact(v, extra_secrets) for v in payload)
    return payload


_TRUNCATION_SUFFIX = "…[REDACTED]"


def redact_and_cap(payload: str, extra_secrets: Iterable[str], cap: int) -> str:
    """Redact ``payload`` then bound length to ``cap`` characters.

    Preserves the ``***REDACTED***`` signal across truncation: if the full
    redacted message contained a marker but the cap-prefix dropped it, the
    return value ends with ``…[REDACTED]`` so a downstream reader can still
    tell that *something* was stripped. Without this, a secret landing near
    the tail end of the message would leave callers with a plain truncated
    string and no way to distinguish "no secret found" from "secret found,
    then we sliced off the evidence".

    Fails loudly when ``cap`` is too small to fit the redaction suffix:
    silently returning a >cap string would violate the function's
    advertised length bound, and silently returning a bare suffix would
    erase the actual error message. Callers that need a smaller bound
    should slice the result themselves.
    """
    if cap < len(_TRUNCATION_SUFFIX):
        raise ValueError(
            "redact_and_cap: cap must be >= {} (got {})".format(
                len(_TRUNCATION_SUFFIX), cap
            )
        )
    redacted = _redact_string(payload, list(extra_secrets))
    if len(redacted) <= cap:
        return redacted
    head = redacted[:cap]
    if _REDACTED in redacted and _REDACTED not in head:
        return redacted[: cap - len(_TRUNCATION_SUFFIX)] + _TRUNCATION_SUFFIX
    return head
