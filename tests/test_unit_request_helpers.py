"""Pure-helper unit tests for request-level utilities in api/main.py.

These exercise the no-dependency helpers (no FastAPI, no Paradigm, no
network) so the unit-only CI job catches regressions in their behavior
without needing the integration env. Each helper is small and easy to
unit-test; the integration tests exercise the wiring.
"""

from __future__ import annotations

import pytest

from api import main as api_main

pytestmark = pytest.mark.unit


def _request_with(peer: str | None, xff: str | None = None):
    """Build a minimal Request-shaped object for _client_ip().

    Real fastapi.Request constructs scope from ASGI; here we only need
    .client.host and .headers, both of which _client_ip touches.
    """

    class _FakeClient:
        def __init__(self, host: str | None) -> None:
            self.host = host

    class _FakeReq:
        def __init__(self) -> None:
            self.client = _FakeClient(peer) if peer is not None else None
            self.headers = {"X-Forwarded-For": xff} if xff else {}

    return _FakeReq()


def test_client_ip_returns_peer_when_no_xff(monkeypatch):
    """No XFF header -> the raw ASGI peer is the bucket dimension.

    Reason: in the common case (direct uvicorn, no proxy in front), the
    only client identifier we have is the TCP peer; the limiter must
    bucket on it rather than collapsing every caller into 'unknown'."""
    monkeypatch.setattr(api_main.settings, "wb_trusted_proxy_cidrs", "")
    api_main._parse_trusted_proxies.cache_clear()
    assert api_main._client_ip(_request_with("203.0.113.7")) == "203.0.113.7"


def test_client_ip_ignores_xff_from_untrusted_peer(monkeypatch):
    """Untrusted peer + XFF header -> ignore XFF, return peer.

    Reason: an internet-facing uvicorn must not let unauth callers
    rotate the rate-limit bucket by setting X-Forwarded-For at will."""
    monkeypatch.setattr(api_main.settings, "wb_trusted_proxy_cidrs", "")
    api_main._parse_trusted_proxies.cache_clear()
    req = _request_with("203.0.113.7", xff="10.0.0.1")
    assert api_main._client_ip(req) == "203.0.113.7"


def test_client_ip_honors_xff_from_trusted_peer(monkeypatch):
    """Trusted peer + XFF -> the first XFF hop wins.

    Reason: when WB is behind a known reverse proxy, the peer is the
    proxy's IP; the real client IP is in XFF and is the value we want
    to bucket on (so two real clients sharing the same proxy don't
    collapse into one bucket)."""
    monkeypatch.setattr(api_main.settings, "wb_trusted_proxy_cidrs", "10.0.0.0/8")
    api_main._parse_trusted_proxies.cache_clear()
    req = _request_with("10.0.0.1", xff="198.51.100.42, 10.0.0.1")
    assert api_main._client_ip(req) == "198.51.100.42"


def test_client_ip_ignores_xff_when_peer_outside_cidr(monkeypatch):
    """Trusted-proxy CIDR set BUT peer is outside it -> ignore XFF.

    Reason: a misconfigured deployment where the firewall allows
    direct connections in addition to proxied ones must not silently
    trust XFF on the direct path."""
    monkeypatch.setattr(api_main.settings, "wb_trusted_proxy_cidrs", "10.0.0.0/8")
    api_main._parse_trusted_proxies.cache_clear()
    req = _request_with("203.0.113.7", xff="198.51.100.42")
    assert api_main._client_ip(req) == "203.0.113.7"


def test_client_ip_handles_missing_client_gracefully(monkeypatch):
    """request.client is None (rare ASGI configs) -> 'unknown', no crash.

    Reason: starlette may yield request.client == None on certain
    transports; _client_ip must degrade rather than NoneType-AttrError."""
    monkeypatch.setattr(api_main.settings, "wb_trusted_proxy_cidrs", "")
    api_main._parse_trusted_proxies.cache_clear()
    assert api_main._client_ip(_request_with(None)) == "unknown"


def test_parse_trusted_proxies_skips_invalid_entries(monkeypatch, caplog):
    """Invalid CIDR entries log a warning and are skipped, not raised.

    Reason: a typo in the env var must not crash app startup or every
    request; the rest of the list should still apply."""
    api_main._parse_trusted_proxies.cache_clear()
    with caplog.at_level("WARNING"):
        nets = api_main._parse_trusted_proxies("10.0.0.0/8, not-a-cidr, 192.168.0.0/16")
    # Two valid entries survive.
    assert len(nets) == 2
    assert any("not-a-cidr" in rec.message for rec in caplog.records)


def test_client_ip_honors_xff_from_ipv4_mapped_ipv6_peer(monkeypatch):
    """Peer ``::ffff:10.0.0.1`` falls inside ``10.0.0.0/8`` after unmapping.

    Reason: dual-stack uvicorn hands back IPv4-mapped IPv6 peers even for
    genuinely IPv4 callers. Without ``.ipv4_mapped`` unmapping in
    ``_peer_is_trusted_proxy``, a legitimately proxied request would
    silently fail-closed and the limiter would bucket on the proxy IP
    instead of the real client — exact dual-stack footgun called out in
    the second-pass security review."""
    monkeypatch.setattr(api_main.settings, "wb_trusted_proxy_cidrs", "10.0.0.0/8")
    api_main._parse_trusted_proxies.cache_clear()
    req = _request_with("::ffff:10.0.0.1", xff="198.51.100.42, 10.0.0.1")
    assert api_main._client_ip(req) == "198.51.100.42"


def test_peer_is_trusted_proxy_unmaps_ipv4_in_ipv6():
    """``_peer_is_trusted_proxy`` accepts the unmapped form directly.

    Reason: pins the helper's contract independently of ``_client_ip`` so
    a future refactor that bypasses the wrapper still gets the
    dual-stack-correct answer."""

    class _Settings:
        wb_trusted_proxy_cidrs = "10.0.0.0/8"

    original = api_main.settings
    api_main.settings = _Settings()
    api_main._parse_trusted_proxies.cache_clear()
    try:
        assert api_main._peer_is_trusted_proxy("::ffff:10.0.0.1") is True
        assert api_main._peer_is_trusted_proxy("::ffff:172.16.0.1") is False
        assert api_main._peer_is_trusted_proxy("not-an-ip") is False
    finally:
        api_main.settings = original
        api_main._parse_trusted_proxies.cache_clear()


# ---------------------------------------------------------------------------
# _sanitize_upload_filename — Unicode-aware deny-list
# ---------------------------------------------------------------------------


def test_sanitize_filename_strips_path_separators():
    """Path traversal payloads get neutralized; .pdf survives."""
    out = api_main._sanitize_upload_filename("..\\..\\etc/pass\x00wd.pdf")
    assert "/" not in out
    assert "\\" not in out
    assert "\x00" not in out
    assert out.endswith(".pdf")


def test_sanitize_filename_preserves_french():
    """Common French filename survives untouched.

    Reason: the LightOn product is overwhelmingly used on French PDFs
    (see UGAP corpus). An ASCII-only sanitizer broke 'Déclaration
    d'engagement.pdf'; the deny-list approach keeps accented Latin."""
    name = "Déclaration d'engagement — 2026.pdf"
    assert api_main._sanitize_upload_filename(name) == name


def test_sanitize_filename_preserves_cjk():
    """CJK filenames also survive — same rationale as French.

    Reason: the deny-list operates on path-dangerous characters only;
    Unicode letters from any script must pass through."""
    name = "報告書_2026.pdf"
    assert api_main._sanitize_upload_filename(name) == name


def test_sanitize_filename_strips_windows_reserved_chars():
    """Windows-reserved chars (: * ? " < > |) become _.

    Reason: filenames flow into Paradigm uploads + LLM prompts; some
    downstream tooling on Windows file systems chokes on these even
    when they're harmless at the API boundary."""
    out = api_main._sanitize_upload_filename("weird:name*?.pdf")
    assert ":" not in out
    assert "*" not in out
    assert "?" not in out


def test_sanitize_filename_empty_or_none():
    """None or empty input -> 'unnamed' sentinel."""
    assert api_main._sanitize_upload_filename(None) == "unnamed"
    assert api_main._sanitize_upload_filename("") == "unnamed"
    # All-stripped input also collapses to 'unnamed' (e.g. only dots).
    assert api_main._sanitize_upload_filename("...") == "unnamed"


def test_sanitize_filename_truncates_overlong():
    """A 1000-char input gets capped at the documented 200-char limit.

    Reason: unbounded filename strings would land in DeployJob.error,
    /deploy-status responses, and LLM prompt context — bounding the
    length there mirrors the C5 error-truncation rationale."""
    out = api_main._sanitize_upload_filename("a" * 1000 + ".pdf")
    assert len(out) <= 200


def test_sanitize_filename_strips_rtl_override():
    """U+202E (RTL override) gets neutralized — the classic filename spoof.

    Reason: a filename like ``report\\u202efdp.exe`` renders as
    ``reportexe.pdf`` in any UI that respects bidi formatting while the
    underlying bytes still spell ``report.exe``. The deny-list at C4
    claims to defend against LLM-prompt-active glyphs; this pins it."""
    spoofed = "report‮fdp.exe"
    out = api_main._sanitize_upload_filename(spoofed)
    assert "‮" not in out
    # Underlying extension is preserved (just the override is gone).
    assert out.endswith(".exe")


def test_sanitize_filename_strips_zero_width_and_bidi():
    """Zero-width joiners + bidi isolates + BOM all become ``_``.

    Reason: every code point in this set renders invisibly but feeds
    into LLM prompt context where it can flip token ordering or hide
    text from a human reader doing manual review of the filename."""
    bad = "​‍⁦⁩﻿"  # ZWSP, ZWJ, LRI, PDI, BOM
    out = api_main._sanitize_upload_filename(f"a{bad}b.pdf")
    for ch in bad:
        assert ch not in out, f"U+{ord(ch):04x} leaked through"


def test_sanitize_filename_strips_del():
    """DEL (0x7f) is a C0/C1-adjacent control byte the regex must catch.

    Reason: the regex covers \\x00-\\x1f but DEL is 0x7f; same intent
    (no control bytes in filenames that flow into Paradigm / LLM)."""
    out = api_main._sanitize_upload_filename("a\x7fb.pdf")
    assert "\x7f" not in out
    assert out.endswith(".pdf")


def test_sanitize_filename_strips_tag_characters():
    """Plane-14 TAG chars (U+E0000-U+E007F) get stripped.

    Reason: these are invisible ASCII surrogates that LLMs read but
    humans can't see — currently the dominant in-the-wild
    prompt-injection vector for hiding text in filenames + UI labels.
    The docstring at C4 claims defense against LLM-prompt-active glyphs;
    without TAG-char coverage that claim is overstated. Concrete payload
    'report<TAG_a><TAG_b>.pdf' renders as 'report.pdf' to a human while
    feeding 'reportab.pdf' into the LLM's context window."""
    spoof = "report\U000e0061\U000e0062.pdf"  # invisible 'ab' in TAG chars
    out = api_main._sanitize_upload_filename(spoof)
    assert "\U000e0061" not in out
    assert "\U000e0062" not in out
    # Visible content preserved.
    assert out.startswith("report") and out.endswith(".pdf")


def test_sanitize_filename_strips_fullwidth_solidus():
    """U+FF0F (／) renders as ``/`` and must be neutralized.

    Reason: some downstream tooling NFKC-normalizes fullwidth forms
    back to ASCII, which would let ``a／b.pdf`` smuggle a path-sep
    past the obvious ``/`` check. Block the fullwidth form too."""
    out = api_main._sanitize_upload_filename("a／b.pdf")
    assert "／" not in out
    assert out.endswith(".pdf")


def test_sanitize_filename_strips_variation_selectors():
    """U+FE00-U+FE0F (variation selectors) get stripped.

    Reason: VS1-VS16 alter glyph rendering of adjacent characters
    without changing the underlying string identity — a homoglyph
    rendering vector that lets an attacker bias a human reader's
    interpretation of a filename without the bytes giving them away."""
    spoof = "a️b.pdf"  # 'a' + VS16 + 'b'
    out = api_main._sanitize_upload_filename(spoof)
    assert "️" not in out


def test_sanitize_filename_preserves_ascii_letters_and_digits():
    """Round-trip guard that the extended regex didn't widen too far.

    Reason: each new range added to ``_FILENAME_BAD`` risks accidentally
    catching legitimate characters from a Unicode block we didn't think
    about. Pin the common ASCII subset so a future widening regression
    fails this test loudly."""
    name = "Report_2026-q1_v3.pdf"
    assert api_main._sanitize_upload_filename(name) == name
