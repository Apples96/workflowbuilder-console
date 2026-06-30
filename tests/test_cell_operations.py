"""Integration tests for the four cell-level editing endpoints.

Pins the request/response contract for the per-cell operations the frontend
calls during interactive workflow refinement:

- POST /workflows/{id}/cells/{cell_id}/approve
- POST /workflows/{id}/cells/{cell_id}/rerun
- POST /workflows/{id}/cells/{cell_id}/execute-single
- POST /workflows/{id}/cells/{cell_id}/feedback

A live uvicorn subprocess is required (live_server fixture from conftest);
401 tests use a second uvicorn booted against tests.browser._no_auth_app
to defeat the project .env's load_dotenv(override=True) — that override
would otherwise restore LIGHTON_API_KEY in the subprocess and silently
turn every 401 case into a 200.
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Iterator, Optional

import httpx
import pytest

PROJECT_ROOT = Path(__file__).parent.parent

LIGHTON_API_KEY = os.getenv("LIGHTON_API_KEY")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")

# Module-level marker — every test in this file boots uvicorn and (mostly)
# calls live LLM/Paradigm APIs, so the `pytest -m unit` fast lane skips them.
pytestmark = pytest.mark.integration

# Long enough to cover planner cold-start (~30-60s on a cold Anthropic cache)
# plus a Paradigm round trip on top.
_HTTP_TIMEOUT_S = 240.0
_NO_AUTH_HEALTH_TIMEOUT_S = 30.0


# ---------------------------------------------------------------------------
# No-auth backend (for 401 tests only)
# ---------------------------------------------------------------------------
# api/config.py runs load_dotenv(override=True), so the project .env
# unconditionally restores LIGHTON_API_KEY in any uvicorn subprocess that
# imports api.config. tests/browser/_no_auth_app.py imports api.main + clears
# settings.lighton_api_key after dotenv finishes — that's the only known way
# to land at the no-fallback branch of get_paradigm_api_key.


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_for_health(url: str, timeout: float) -> None:
    deadline = time.time() + timeout
    last_err: Optional[Exception] = None
    while time.time() < deadline:
        try:
            r = httpx.get(url, timeout=2.0)
            if r.status_code == 200:
                return
        except httpx.RequestError as e:
            last_err = e
        time.sleep(0.2)
    raise RuntimeError(f"no-auth backend at {url} never became ready (last error: {last_err!r})")


@pytest.fixture(scope="module")
def live_server_no_auth() -> Iterator[str]:
    """Boot uvicorn against tests.browser._no_auth_app:app with LIGHTON_API_KEY
    stripped from the subprocess env. Yields a base URL whose handlers receive
    401 from get_paradigm_api_key when no key is supplied via header or query.
    """
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"

    env = dict(os.environ)
    env.pop("LIGHTON_API_KEY", None)
    env["PYTHONUNBUFFERED"] = "1"

    proc = subprocess.Popen(
        [
            sys.executable, "-m", "uvicorn", "tests.browser._no_auth_app:app",
            "--host", "127.0.0.1", "--port", str(port),
        ],
        env=env,
        cwd=str(PROJECT_ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        try:
            _wait_for_health(f"{base_url}/health", _NO_AUTH_HEALTH_TIMEOUT_S)
        except RuntimeError as exc:
            try:
                output = proc.stdout.read(8192).decode("utf-8", errors="replace") if proc.stdout else ""
            except Exception:
                output = ""
            proc.terminate()
            raise RuntimeError(
                f"no-auth uvicorn failed to start on port {port}: {exc}\nstdout:\n{output}"
            ) from exc
        yield base_url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


# ---------------------------------------------------------------------------
# Workflow + cell setup (shared across the whole module)
# ---------------------------------------------------------------------------
# Creating a cell-based workflow runs the planner (~30s on a cold cache);
# calling execute-single adds a code-gen + Paradigm round trip on top. The
# two workflow-creation fixtures below are intentionally independent — they
# create dedicated workflows rather than sharing one. The reason is the
# code-gen regression test (TestExecuteSingle::test_happy_path_generates_code_and_executes):
# if cell_workflow_no_code's cell were ever mutated to have generated_code
# (e.g. by another test reusing the same cell via cell_workflow), the
# `if not cell.generated_code:` branch in api/main.py would be silently
# bypassed and the regression would not be exercised.


def _create_cell_workflow(base_url: str, name: str) -> dict:
    """POST /workflows-cell-based against ``base_url`` with the simplest
    workflow that yields a single executable cell, and return
    {workflow_id, cell_id, base_url}. Asserts on the response so callers
    don't have to repeat the boilerplate.
    """
    headers = {
        "Content-Type": "application/json",
        "X-Paradigm-Api-Key": LIGHTON_API_KEY,
    }
    with httpx.Client(timeout=_HTTP_TIMEOUT_S) as client:
        # Tiny pure-Python workflow — the planner produces a single
        # computation cell with no Paradigm-tool dependencies, keeping
        # the fixture as cheap as the cell pipeline allows.
        resp = client.post(
            f"{base_url}/api/workflows-cell-based",
            headers=headers,
            json={
                "description": "Compute the sum of 2 and 2 and return the result.",
                "name": name,
            },
        )
        assert resp.status_code == 200, resp.text
        wf = resp.json()
        cells = wf.get("cells") or []
        assert cells, "planner returned 0 cells — cannot exercise cell-level endpoints"
    return {"workflow_id": wf["id"], "cell_id": cells[0]["id"], "base_url": base_url}


@pytest.fixture(scope="module")
def cell_workflow_no_code(live_server) -> dict:
    """Dedicated planner-only workflow whose cell has no generated_code yet.

    Used exclusively by the execute-single code-gen regression test —
    keeping it disjoint from cell_workflow's workflow guarantees the
    `if not cell.generated_code:` branch in api/main.py actually runs
    when the test calls execute-single.

    Skips cleanly without API keys so the integration suite still passes
    in environments that lack ANTHROPIC_API_KEY (e.g. the CI fast lane).
    """
    if not LIGHTON_API_KEY:
        pytest.skip("LIGHTON_API_KEY not set — required for /workflows-cell-based")
    if not ANTHROPIC_API_KEY:
        pytest.skip("ANTHROPIC_API_KEY not set — required for the planner")
    return _create_cell_workflow(live_server, name="test-cell-operations-no-code")


@pytest.fixture(scope="module")
def cell_workflow(live_server) -> dict:
    """Dedicated workflow whose first cell already has generated_code (via
    one execute-single call). Used by every test that needs a ready-to-rerun
    cell — approve, rerun (all cases), feedback (all cases). Independent of
    cell_workflow_no_code on purpose: see the module-level comment above.
    """
    if not LIGHTON_API_KEY:
        pytest.skip("LIGHTON_API_KEY not set — required for /workflows-cell-based + execute-single")
    if not ANTHROPIC_API_KEY:
        pytest.skip("ANTHROPIC_API_KEY not set — required for cell code generation")

    workflow = _create_cell_workflow(live_server, name="test-cell-operations-with-code")
    headers = {
        "Content-Type": "application/json",
        "X-Paradigm-Api-Key": LIGHTON_API_KEY,
    }
    with httpx.Client(timeout=_HTTP_TIMEOUT_S) as client:
        exec_resp = client.post(
            f"{live_server}/api/workflows/{workflow['workflow_id']}/cells/{workflow['cell_id']}/execute-single",
            headers=headers,
            json={"user_input": "compute 2+2"},
        )
        assert exec_resp.status_code == 200, exec_resp.text
    return workflow


@pytest.fixture(scope="module")
def cell_workflow_on_no_auth(live_server_no_auth) -> dict:
    """Bootstrap a minimal cell-based workflow on the no-auth backend so the
    feedback 401 test can hit the post-404, pre-LLM branch where the
    Paradigm key is finally validated.

    Probes an unauthenticated endpoint at fixture setup and asserts 401 —
    if tests/browser/_no_auth_app.py ever regresses (e.g. someone removes
    the ``settings.lighton_api_key = ""`` line) the probe fails here with
    a clear "shim broken" message instead of letting the downstream 401
    test fail with the misleading "expected 401, got 200".
    """
    if not LIGHTON_API_KEY:
        pytest.skip("LIGHTON_API_KEY not set — required to bootstrap workflow on no-auth backend")
    if not ANTHROPIC_API_KEY:
        pytest.skip("ANTHROPIC_API_KEY not set — required for the planner")

    # Pre-flight: confirm the no-auth shim defeated the .env fallback. The
    # rerun handler validates the Paradigm key before any 404 lookup, so a
    # keyless POST with fake IDs lands directly on the 401 branch.
    fake = str(uuid.uuid4())
    with httpx.Client(timeout=_HTTP_TIMEOUT_S) as client:
        probe = client.post(
            f"{live_server_no_auth}/api/workflows/{fake}/cells/{fake}/rerun",
            headers={"Content-Type": "application/json"},
        )
    assert probe.status_code == 401, (
        f"no-auth shim is not blocking unauthenticated requests "
        f"(got {probe.status_code}); check tests/browser/_no_auth_app.py — "
        f"settings.lighton_api_key may not have been cleared after .env load"
    )

    return _create_cell_workflow(live_server_no_auth, name="test-cell-operations-no-auth")


@pytest.fixture
def auth_headers() -> dict:
    """JSON + Paradigm-key headers for authenticated calls. Tests that should
    skip without the key call this from a context where cell_workflow already
    skipped, so re-checking here would double-skip — assert instead.
    """
    assert LIGHTON_API_KEY, "auth_headers requires LIGHTON_API_KEY"
    return {
        "Content-Type": "application/json",
        "X-Paradigm-Api-Key": LIGHTON_API_KEY,
    }


# ===========================================================================
# Approve
# ===========================================================================


class TestApprove:
    """POST /workflows/{id}/cells/{cell_id}/approve."""

    async def test_happy_path(self, live_server, cell_workflow, auth_headers):
        """Guards the approve contract: 200 + {success: true, message}.

        Frontend reads `success` to toggle the per-cell approval UI; renaming
        or dropping that key would silently break the editing panel without
        any backend error.
        """
        wf = cell_workflow["workflow_id"]
        cell = cell_workflow["cell_id"]
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S) as client:
            resp = await client.post(
                f"{live_server}/api/workflows/{wf}/cells/{cell}/approve",
                headers=auth_headers,
            )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["success"] is True
        assert "message" in body
        assert cell in body["message"]

    async def test_404_unknown_workflow(self, live_server, auth_headers):
        """Guards that approve returns 404 (not 500) when the workflow id
        does not exist — the typo-in-URL case from the editing UI.
        """
        fake = str(uuid.uuid4())
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S) as client:
            resp = await client.post(
                f"{live_server}/api/workflows/{fake}/cells/{fake}/approve",
                headers=auth_headers,
            )
        assert resp.status_code == 404, resp.text
        assert "Workflow not found" in resp.json().get("detail", "")

    async def test_does_not_require_paradigm_key(self, live_server_no_auth):
        """Pins the current invariant that approve is unauthenticated.

        The endpoint only acknowledges a user UI choice and never calls
        Paradigm, so it intentionally has no get_paradigm_api_key() check.
        If a future change adds one, this test fails loudly so the
        regression is reviewed rather than silently breaking the no-key
        editing path.
        """
        fake = str(uuid.uuid4())
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S) as client:
            resp = await client.post(
                f"{live_server_no_auth}/api/workflows/{fake}/cells/{fake}/approve",
                headers={"Content-Type": "application/json"},
            )
        # 401 here would mean a Paradigm-key check has been added — that's
        # the regression we want to catch. 404 is the expected status for
        # the unknown workflow id we passed.
        assert resp.status_code != 401, (
            f"approve unexpectedly required a Paradigm API key (got {resp.status_code}): {resp.text}"
        )
        assert resp.status_code == 404, resp.text


# ===========================================================================
# Execute-single
# ===========================================================================


class TestExecuteSingle:
    """POST /workflows/{id}/cells/{cell_id}/execute-single."""

    async def test_happy_path_generates_code_and_executes(
        self, live_server, cell_workflow_no_code, auth_headers,
    ):
        """Guards execute-single end-to-end on a freshly-planned cell with no
        generated_code. The endpoint must (a) generate code via the cell
        generator, (b) execute it, and (c) return success + output + variables.

        Regression: api/main.py once unpacked the cell generator's single
        return value into two variables (`description, code = ...`), causing
        every fresh cell to 500 with 'too many values to unpack'. This test
        pins that contract so the bug cannot return silently.
        """
        wf = cell_workflow_no_code["workflow_id"]
        cell = cell_workflow_no_code["cell_id"]
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S) as client:
            resp = await client.post(
                f"{live_server}/api/workflows/{wf}/cells/{cell}/execute-single",
                headers=auth_headers,
                json={"user_input": "compute 2+2"},
            )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["success"] is True
        # `code` is the generated code now stored on the cell. Executability
        # is already pinned by `success: true` (the cell ran), so the only
        # extra property worth checking is non-emptiness.
        assert body.get("code"), "execute-single returned no generated code"
        assert "variables" in body
        assert isinstance(body["variables"], list)
        assert "output_variables" in body
        assert isinstance(body["output_variables"], dict)

    async def test_happy_path_uses_existing_code(
        self, live_server, cell_workflow, auth_headers,
    ):
        """Guards the production-common path through execute-single: cell
        already has generated_code, so the endpoint skips the code-gen
        branch and just executes. This is the path the frontend hits on
        every replay during interactive editing.

        Capturing the cell's code via /plan before and after lets us pin
        that the endpoint did NOT regenerate — a silent regeneration
        would erase any user edits to the code field without warning.
        """
        wf = cell_workflow["workflow_id"]
        cell_id = cell_workflow["cell_id"]
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S) as client:
            plan_before = await client.get(
                f"{live_server}/api/workflows/{wf}/plan",
                headers=auth_headers,
            )
            assert plan_before.status_code == 200
            code_before = next(
                c for c in plan_before.json()["cells"] if c["id"] == cell_id
            )["generated_code"]
            assert code_before, "cell_workflow fixture did not populate generated_code"

            resp = await client.post(
                f"{live_server}/api/workflows/{wf}/cells/{cell_id}/execute-single",
                headers=auth_headers,
                json={"user_input": "compute 2+2"},
            )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["success"] is True
        assert body["code"] == code_before, (
            "execute-single regenerated code on a cell that already had it — "
            "this would silently erase user edits"
        )

    async def test_404_unknown_workflow(self, live_server, auth_headers):
        """Guards 404 (not 500) when the workflow id does not exist. The
        endpoint validates the Paradigm key first, so a real key + fake
        workflow id is the only way to land at the workflow-404 branch.
        """
        fake = str(uuid.uuid4())
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S) as client:
            resp = await client.post(
                f"{live_server}/api/workflows/{fake}/cells/{fake}/execute-single",
                headers=auth_headers,
                json={"user_input": "anything"},
            )
        assert resp.status_code == 404, resp.text
        assert "Workflow not found" in resp.json().get("detail", "")

    async def test_404_unknown_cell(self, live_server, cell_workflow, auth_headers):
        """Guards 404 when the workflow exists but the cell id does not —
        protects against UUID drift between frontend state and backend plan.
        """
        wf = cell_workflow["workflow_id"]
        fake_cell = str(uuid.uuid4())
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S) as client:
            resp = await client.post(
                f"{live_server}/api/workflows/{wf}/cells/{fake_cell}/execute-single",
                headers=auth_headers,
                json={"user_input": "anything"},
            )
        assert resp.status_code == 404, resp.text
        assert "Cell not found" in resp.json().get("detail", "")

    async def test_401_missing_paradigm_key(self, live_server_no_auth):
        """Guards 401 when the request omits the Paradigm key and no .env
        fallback is in play. The endpoint checks the key before reading
        the workflow, so fake IDs are sufficient.
        """
        fake = str(uuid.uuid4())
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S) as client:
            resp = await client.post(
                f"{live_server_no_auth}/api/workflows/{fake}/cells/{fake}/execute-single",
                headers={"Content-Type": "application/json"},
                json={"user_input": "anything"},
            )
        assert resp.status_code == 401, resp.text
        assert "Paradigm API key required" in resp.json().get("detail", "")


# ===========================================================================
# Rerun
# ===========================================================================


class TestRerun:
    """POST /workflows/{id}/cells/{cell_id}/rerun."""

    async def test_happy_path(self, live_server, cell_workflow, auth_headers):
        """Guards the rerun contract on a cell whose generated_code is already
        populated: 200 + {success, output, variables, variable_values, code}.

        Frontend reads `code` and `variable_values` to refresh the editing
        panel after a rerun; renaming or dropping either key would silently
        break the UI without any backend error.
        """
        wf = cell_workflow["workflow_id"]
        cell = cell_workflow["cell_id"]
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S) as client:
            resp = await client.post(
                f"{live_server}/api/workflows/{wf}/cells/{cell}/rerun",
                headers=auth_headers,
            )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["success"] is True
        assert "output" in body
        assert "variables" in body and isinstance(body["variables"], list)
        assert "variable_values" in body
        assert body.get("code"), "rerun returned empty code"

    async def test_404_unknown_workflow(self, live_server, auth_headers):
        """Guards 404 (not 500) when the workflow id does not exist. The
        endpoint validates the Paradigm key first, so a real key + fake
        workflow id is the only way to land at the workflow-404 branch.
        """
        fake = str(uuid.uuid4())
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S) as client:
            resp = await client.post(
                f"{live_server}/api/workflows/{fake}/cells/{fake}/rerun",
                headers=auth_headers,
            )
        assert resp.status_code == 404, resp.text
        assert "Workflow not found" in resp.json().get("detail", "")

    async def test_404_unknown_cell(self, live_server, cell_workflow, auth_headers):
        """Guards 404 when the workflow exists but the cell id does not —
        protects against UUID drift between frontend state and backend plan.
        """
        wf = cell_workflow["workflow_id"]
        fake_cell = str(uuid.uuid4())
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S) as client:
            resp = await client.post(
                f"{live_server}/api/workflows/{wf}/cells/{fake_cell}/rerun",
                headers=auth_headers,
            )
        assert resp.status_code == 404, resp.text
        assert "Cell not found" in resp.json().get("detail", "")

    async def test_401_missing_paradigm_key(self, live_server_no_auth):
        """Guards 401 when the request omits the Paradigm key and no .env
        fallback is in play. Booted via the no_auth_app shim because the
        project's load_dotenv(override=True) would otherwise restore the
        key in the subprocess and turn this 401 into a 200/404.
        """
        fake = str(uuid.uuid4())
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S) as client:
            resp = await client.post(
                f"{live_server_no_auth}/api/workflows/{fake}/cells/{fake}/rerun",
                headers={"Content-Type": "application/json"},
            )
        assert resp.status_code == 401, resp.text
        assert "Paradigm API key required" in resp.json().get("detail", "")

    async def test_re_executes_completed_cell(
        self, live_server, cell_workflow, auth_headers,
    ):
        """Pins the issue-#15 invariant that rerun re-enters the execution
        flow when called on a COMPLETED cell.

        Step 1 reruns once so the cell is guaranteed to be COMPLETED
        afterwards (rerun calls cell.mark_completed) and captures the
        cell's executed_at timestamp. Step 2 reruns again on that COMPLETED
        cell and asserts executed_at strictly advanced — that's the only
        observable proof that the endpoint actually re-executed the code
        rather than short-circuiting on the existing COMPLETED state.

        A small sleep between the two reruns guards against timestamp
        collisions on machines whose datetime.utcnow() resolution is
        coarser than a sub-millisecond rerun could otherwise produce.
        """
        wf = cell_workflow["workflow_id"]
        cell = cell_workflow["cell_id"]
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S) as client:
            first = await client.post(
                f"{live_server}/api/workflows/{wf}/cells/{cell}/rerun",
                headers=auth_headers,
            )
            assert first.status_code == 200, first.text

            # Capture the post-first-rerun state from the persisted plan.
            plan_resp = await client.get(
                f"{live_server}/api/workflows/{wf}/plan",
                headers=auth_headers,
            )
            assert plan_resp.status_code == 200, plan_resp.text
            target = next(c for c in plan_resp.json()["cells"] if c["id"] == cell)
            assert target["status"] == "completed", (
                f"cell did not reach COMPLETED after first rerun: status={target['status']!r}"
            )
            executed_at_before = target.get("executed_at")
            assert executed_at_before, (
                "cell.executed_at not populated after rerun — "
                "WorkflowPlanResponse may be hiding it"
            )

            # Force a separable timestamp on the second rerun.
            time.sleep(0.05)

            # Second rerun on the COMPLETED cell — must re-execute, not skip.
            second = await client.post(
                f"{live_server}/api/workflows/{wf}/cells/{cell}/rerun",
                headers=auth_headers,
            )
            assert second.status_code == 200, second.text

            plan_after = await client.get(
                f"{live_server}/api/workflows/{wf}/plan",
                headers=auth_headers,
            )
        assert plan_after.status_code == 200, plan_after.text
        target_after = next(c for c in plan_after.json()["cells"] if c["id"] == cell)
        assert target_after["status"] == "completed"
        assert target_after.get("executed_at") and target_after["executed_at"] > executed_at_before, (
            f"executed_at did not advance — rerun appears to have short-circuited "
            f"(before={executed_at_before!r}, after={target_after.get('executed_at')!r})"
        )


# ===========================================================================
# Feedback
# ===========================================================================


class TestFeedback:
    """POST /workflows/{id}/cells/{cell_id}/feedback."""

    async def test_happy_path(self, live_server, cell_workflow, auth_headers):
        """Guards the feedback contract: 200 + {success, message, new_code}.

        Frontend reads `new_code` to refresh the editing panel after a
        regeneration; renaming or dropping that key would silently break
        the in-place code update without any backend error.
        """
        wf = cell_workflow["workflow_id"]
        cell = cell_workflow["cell_id"]
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S) as client:
            resp = await client.post(
                f"{live_server}/api/workflows/{wf}/cells/{cell}/feedback",
                headers=auth_headers,
                json={"feedback": "Add a print statement that explains the result."},
            )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["success"] is True
        assert "message" in body
        assert body.get("new_code"), "feedback returned empty new_code"

    async def test_404_unknown_workflow(self, live_server, auth_headers):
        """Guards 404 (not 500) when the workflow id does not exist. The
        feedback handler validates the workflow before reading the
        Paradigm key, so the test sends auth headers anyway to mirror
        real frontend usage.
        """
        fake = str(uuid.uuid4())
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S) as client:
            resp = await client.post(
                f"{live_server}/api/workflows/{fake}/cells/{fake}/feedback",
                headers=auth_headers,
                json={"feedback": "Make it shorter."},
            )
        assert resp.status_code == 404, resp.text
        assert "Workflow not found" in resp.json().get("detail", "")

    async def test_404_unknown_cell(self, live_server, cell_workflow, auth_headers):
        """Guards 404 when the workflow exists but the cell id does not —
        protects against UUID drift between frontend state and backend plan.
        """
        wf = cell_workflow["workflow_id"]
        fake_cell = str(uuid.uuid4())
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S) as client:
            resp = await client.post(
                f"{live_server}/api/workflows/{wf}/cells/{fake_cell}/feedback",
                headers=auth_headers,
                json={"feedback": "Make it shorter."},
            )
        assert resp.status_code == 404, resp.text
        assert "Cell not found" in resp.json().get("detail", "")

    async def test_401_missing_paradigm_key(self, cell_workflow_on_no_auth):
        """Guards 401 on the post-404, pre-LLM branch where get_paradigm_api_key
        is finally invoked. Requires real workflow + cell IDs on the no-auth
        backend, which is why this test relies on the cell_workflow_on_no_auth
        bootstrap rather than reusing fake IDs.
        """
        wf = cell_workflow_on_no_auth["workflow_id"]
        cell = cell_workflow_on_no_auth["cell_id"]
        base = cell_workflow_on_no_auth["base_url"]
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S) as client:
            resp = await client.post(
                f"{base}/api/workflows/{wf}/cells/{cell}/feedback",
                headers={"Content-Type": "application/json"},
                json={"feedback": "Make it shorter."},
            )
        assert resp.status_code == 401, resp.text
        assert "Paradigm API key required" in resp.json().get("detail", "")

    async def test_regenerates_code_retrievable_via_plan(
        self, live_server, cell_workflow, auth_headers,
    ):
        """Pins the issue-#15 invariant 'feedback string stored and retrievable'
        as: feedback regenerates cell.generated_code, persists it, flips the
        cell back to READY, and the new code is retrievable via /plan.

        WorkflowCell has no `feedback` field; the feedback string itself is
        not persisted, only its effect on generated_code. The contract pinned
        here is that effect — if a future change drops persistence, the
        regenerated code would not survive a /plan refetch and this test
        would catch it.
        """
        wf = cell_workflow["workflow_id"]
        cell = cell_workflow["cell_id"]
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S) as client:
            resp = await client.post(
                f"{live_server}/api/workflows/{wf}/cells/{cell}/feedback",
                headers=auth_headers,
                json={"feedback": "Rename the result variable to 'total'."},
            )
            assert resp.status_code == 200, resp.text
            new_code = resp.json()["new_code"]
            assert new_code, "feedback returned empty new_code"

            plan_resp = await client.get(
                f"{live_server}/api/workflows/{wf}/plan",
                headers=auth_headers,
            )
        assert plan_resp.status_code == 200, plan_resp.text
        cells = plan_resp.json()["cells"]
        target = next(c for c in cells if c["id"] == cell)
        assert target["generated_code"] == new_code, (
            "regenerated code did not persist on the cell"
        )
        assert target["status"] == "ready", (
            f"feedback did not flip cell back to READY: status={target['status']!r}"
        )
