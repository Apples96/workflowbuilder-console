"""Redaction guards against accidentally leaking tokens into a GitLab issue.
Workflow descriptions and cell outputs can echo headers; we strip them
belt-and-suspenders before the body is rendered."""

import pytest

from api.workflow.bug_report.redact import redact, redact_and_cap


@pytest.mark.unit
def test_redacts_bearer_tokens():
    """Auth headers pasted into descriptions must never reach GitLab."""
    out = redact(
        "calling API with Authorization: Bearer sk-abc123xyz", extra_secrets=[]
    )
    assert "sk-abc123xyz" not in out
    assert "REDACTED" in out


@pytest.mark.unit
def test_redacts_named_keys():
    """Named-key patterns like LIGHTON_API_KEY=value are common in error
    strings and must be blanked."""
    out = redact("env LIGHTON_API_KEY=glpat-deadbeef other", extra_secrets=[])
    assert "glpat-deadbeef" not in out


@pytest.mark.unit
def test_redacts_literal_secret_values():
    """The active server token may appear in error tracebacks even without
    a key= prefix — redact by literal match when we know its value."""
    secret = "super-secret-token-xyz"
    out = redact(
        "response: super-secret-token-xyz returned 401", extra_secrets=[secret]
    )
    assert secret not in out


@pytest.mark.unit
def test_short_literal_secrets_are_ignored():
    """Refuse to redact strings shorter than 8 chars to avoid corrupting
    legitimate words. Real tokens are always longer than 8 chars."""
    out = redact("the cat sat on the mat", extra_secrets=["cat"])
    assert "the cat sat on the mat" == out


@pytest.mark.unit
def test_recurses_into_dicts_and_lists():
    """Workflow state is passed in as nested dicts and lists — redaction
    must reach every string leaf."""
    payload = {
        "outer": "fine",
        "nested": {
            "key": "Authorization: Bearer leak-this",
            "list": ["plain", "ANTHROPIC_API_KEY=sk-leak"],
        },
    }
    out = redact(payload, extra_secrets=[])
    assert "leak-this" not in str(out)
    assert "sk-leak" not in str(out)
    assert out["outer"] == "fine"


@pytest.mark.unit
def test_non_string_leaves_pass_through():
    """Ints, bools, None, floats — leave alone."""
    payload = {"x": 1, "y": True, "z": None, "w": 3.14}
    assert redact(payload, extra_secrets=[]) == payload


@pytest.mark.unit
def test_redacts_anthropic_sk_ant_keys():
    """An Anthropic key pasted bare into a traceback (no env-var name in
    front) must still be redacted — MR #33 review B2."""
    leak = "sk-ant-api03-AbCdEf0123456789xYzAbCdEf0123456789"
    out = redact(f"RuntimeError: bad key {leak} returned 401", extra_secrets=[])
    assert leak not in out
    assert "REDACTED" in out


@pytest.mark.unit
def test_redacts_glpat_keys():
    """GitLab PATs are recognizable by the ``glpat-`` prefix; redact them
    even without an env-var name in front of them."""
    leak = "glpat-aBcDeF0123456789xYzAb"
    out = redact(f"trying token {leak} now", extra_secrets=[])
    assert leak not in out


@pytest.mark.unit
def test_redacts_aws_akia_keys():
    """An AWS access key ID has a fixed prefix and length — easy to catch
    even when it appears bare in a log line."""
    leak = "AKIAIOSFODNN7EXAMPLE"
    out = redact(f"creds: {leak} in env", extra_secrets=[])
    assert leak not in out


@pytest.mark.unit
def test_redacts_jwt_tokens():
    """A JWT in three dot-separated base64 segments must be redacted,
    e.g. when an auth library echoes one into an error message."""
    leak = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    out = redact(f"jwt was {leak}", extra_secrets=[])
    assert "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c" not in out


@pytest.mark.unit
def test_redacts_openai_style_sk_keys():
    """Generic ``sk-`` prefix with enough entropy (20+ chars) must be
    redacted; doesn't fire on Anthropic ``sk-ant-…`` which has its own
    pattern."""
    leak = "sk-proj-abcdefghijklmnopqrstuvwxyz0123456789"
    out = redact(f"using {leak} now", extra_secrets=[])
    assert leak not in out


@pytest.mark.unit
def test_redacts_generic_api_key_kv():
    """Generic ``api_key=…``, ``token=…``, ``secret=…`` patterns from
    config dumps must be redacted even when the variable name isn't one
    of our known ones."""
    for kv in (
        "api_key=abcdef0123456789abcdef",
        "api-key: xyzabcdefgh12345678",
        "access_token=tok_abcdefgh12345678",
        "auth_token=bearer-like-abcdefgh12345678",
        "secret_key=s3cretsecretsecret",
        "secret=foobarbazfoobarbaz",
    ):
        out = redact(kv, extra_secrets=[])
        assert "REDACTED" in out, f"failed to redact: {kv}"
        # Key name should still be visible (we redacted the value, not the key)
        assert kv.split("=" if "=" in kv else ":")[0] in out


@pytest.mark.unit
def test_does_not_corrupt_short_sk_strings():
    """A short ``sk-12345`` is not a real key — leave it alone so we don't
    mangle legitimate text that happens to start with ``sk-``."""
    out = redact("function sk-1234 short", extra_secrets=[])
    assert out == "function sk-1234 short"


@pytest.mark.unit
def test_does_not_corrupt_short_akia_strings():
    """``AKIA`` followed by fewer than 16 base32 chars must not be redacted
    — real AWS access key IDs are always exactly 16 chars after the prefix."""
    out = redact("identifier AKIA0001 here", extra_secrets=[])
    assert out == "identifier AKIA0001 here"


# ---------------------------------------------------------------------------
# redact_and_cap — preserve the ***REDACTED*** signal across truncation
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_redact_and_cap_below_cap_returns_redacted_string():
    """Short input round-trips through plain redaction; cap is a no-op.

    Reason: callers depend on redact_and_cap being a drop-in for short
    messages too — if the cap path mutated short input, the migration
    from ``redact(...)[:N]`` would silently change behavior."""
    out = redact_and_cap("hello Bearer sk-abc12345 world", extra_secrets=[], cap=200)
    assert "sk-abc12345" not in out
    assert "***REDACTED***" in out
    assert len(out) <= 200


@pytest.mark.unit
def test_redact_and_cap_preserves_sentinel_when_truncation_drops_it():
    """A secret near the tail must not be silently truncated out of the marker.

    Reason: without this, an exception whose ``?api_key=…`` lands near the
    500-char cap would emerge as a plain truncated message — a poller
    would have no way to tell that redaction actually fired. The suffix
    promise is the contract; the test pins it."""
    # 480 chars of harmless text, then a Bearer token past the cap.
    long_prefix = "x" * 480
    payload = f"{long_prefix} Authorization: Bearer sk-ant-{'A' * 30}"
    out = redact_and_cap(payload, extra_secrets=[], cap=500)
    # Cap promise holds.
    assert len(out) <= 500
    # Either the marker survived in the prefix, or we appended the suffix.
    assert "***REDACTED***" in out or out.endswith("…[REDACTED]")
    # The secret itself never lands in the output.
    assert "sk-ant-AAAA" not in out


@pytest.mark.unit
def test_redact_and_cap_does_not_append_suffix_when_no_redaction_happened():
    """If nothing was redacted, truncation must look like a plain prefix.

    Reason: appending ``…[REDACTED]`` to a clean message would falsely
    signal that a secret was stripped — pollers (and humans) rely on the
    sentinel meaning what it says."""
    plain = "x" * 600
    out = redact_and_cap(plain, extra_secrets=[], cap=500)
    assert len(out) == 500
    assert "REDACTED" not in out
    assert not out.endswith("…[REDACTED]")
    assert out == "x" * 500


@pytest.mark.unit
def test_redact_and_cap_raises_when_cap_too_small_for_suffix():
    """cap below ``len('…[REDACTED]')`` raises rather than silently violating its contract.

    Reason: the function's name promises a length bound. With a cap of
    e.g. 5, the previous ``max(0, cap - 11) + suffix`` arithmetic would
    silently return an 11-char string — exceeding cap. Worse, padding
    with just the suffix would erase the actual error content. Per
    CLAUDE.md ``fail loudly``: the caller picked a cap they can't
    fulfill, so surface that as ValueError rather than papering over it.

    Unreachable in production today (all three callsites use cap=500),
    but this is the same convergent-finding shape both round-2 reviewers
    flagged about ``_finalize_bg_task_on_crash`` — the guard exists so
    a future caller can't reintroduce the bug."""
    with pytest.raises(ValueError, match="cap must be >="):
        redact_and_cap("x" * 100, extra_secrets=[], cap=5)


@pytest.mark.unit
def test_redact_and_cap_extra_secret_at_tail_is_signalled():
    """A literal extra_secret landing past the cap still produces a signalled output.

    Reason: ``redact_and_cap`` is called from /workflows/build and
    /run-and-deploy error paths with the caller's Paradigm key in
    ``extra_secrets``. A bare-key leak at the message tail must not
    emerge unmarked just because truncation dropped the marker."""
    secret = "paradigm-deadbeef-1234567890"
    payload = ("x" * 490) + " " + secret + " trailing"
    out = redact_and_cap(payload, extra_secrets=[secret], cap=500)
    assert len(out) <= 500
    assert secret not in out
    assert "***REDACTED***" in out or out.endswith("…[REDACTED]")
