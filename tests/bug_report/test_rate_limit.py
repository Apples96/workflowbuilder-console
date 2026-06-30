"""Rate limiter — prevents bug-report spam from a single API key. Five
reports per hour matches the spec; tests use small windows for speed."""

import pytest

from api.workflow.bug_report.rate_limit import RateLimiter, RateLimited


@pytest.mark.unit
def test_allows_first_n_calls():
    """A fresh key is allowed up to ``max_calls`` before being blocked."""
    rl = RateLimiter(max_calls=3, window_seconds=60)
    for _ in range(3):
        rl.check("key-a")
    # 4th raises
    with pytest.raises(RateLimited):
        rl.check("key-a")


@pytest.mark.unit
def test_distinct_keys_have_separate_buckets():
    """Two different API keys never share a bucket — one user's heavy
    reporting must not block another user."""
    rl = RateLimiter(max_calls=1, window_seconds=60)
    rl.check("key-a")
    rl.check("key-b")  # must not raise


@pytest.mark.unit
def test_bucket_refills_after_window(monkeypatch):
    """After the window passes, the key can call again — otherwise a user
    is locked out forever after one bad day."""
    fake_time = [1000.0]
    monkeypatch.setattr(
        "api.workflow.bug_report.rate_limit.time.monotonic",
        lambda: fake_time[0],
    )

    rl = RateLimiter(max_calls=1, window_seconds=10)
    rl.check("key-a")
    with pytest.raises(RateLimited):
        rl.check("key-a")

    fake_time[0] += 11
    rl.check("key-a")  # must not raise


@pytest.mark.unit
def test_retry_after_in_exception():
    """The RateLimited exception carries Retry-After seconds, so the
    endpoint can surface it in a header for the client."""
    rl = RateLimiter(max_calls=1, window_seconds=60)
    rl.check("key-a")
    with pytest.raises(RateLimited) as exc_info:
        rl.check("key-a")
    assert 0 < exc_info.value.retry_after_seconds <= 60
