"""Loop isolation canary.

Verifies that asyncio_default_test_loop_scope = "function" (pyproject.toml)
is actually in effect: two consecutive async tests must receive distinct event
loop objects.  If the setting were ignored (e.g. pytest-asyncio < 0.26 installed),
both tests would share one loop and the second assertion would fail.
"""

import asyncio

import pytest

pytestmark = pytest.mark.unit

_first_loop: asyncio.AbstractEventLoop | None = None


async def test_loop_isolation_records_first_loop():
    """Canary part 1: record this test's event loop identity."""
    global _first_loop
    _first_loop = asyncio.get_running_loop()
    assert _first_loop is not None


async def test_loop_isolation_verifies_second_loop_is_fresh():
    """Canary part 2: must run in a different loop than part 1.

    Guards against asyncio_default_test_loop_scope being silently ignored
    (pytest-asyncio < 0.26 silently drops the setting; loop reuse would then
    cause RuntimeError: Runner.run() in the broader suite).
    """
    assert _first_loop is not None, (
        "Canary part 1 did not record a loop — run the full file, not just this test."
    )
    current = asyncio.get_running_loop()
    assert current is not _first_loop, (
        "Both canary tests ran in the same event loop — "
        "asyncio_default_test_loop_scope=function is not taking effect. "
        "Check that pytest-asyncio >= 0.26 is installed."
    )
