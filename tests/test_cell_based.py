"""pytest integration tests for the cell-based workflow API."""

import json
import os

import aiohttp
import pytest
import requests

BASE_URL = os.getenv("API_BASE_URL", "http://localhost:8000")
API_BASE = "{}/api".format(BASE_URL)

_WORKFLOW_PAYLOAD = {
    "description": "Search for documents about artificial intelligence and summarize the key findings",
    "name": "AI Document Search",
}


def _post_workflow_or_skip():
    """POST to create a workflow. Skips on connection-absent failures (ConnectionError);
    fails loudly on timeout (server present but hung) or bad responses."""
    try:
        resp = requests.post(
            "{}/workflows-cell-based".format(API_BASE),
            json=_WORKFLOW_PAYLOAD,
            timeout=60,
        )
    except requests.exceptions.Timeout:
        pytest.fail("Server timed out at {} — server is present but unresponsive".format(BASE_URL))
    except requests.exceptions.SSLError as e:
        pytest.fail("SSL error at {} — server reachable but TLS broken: {}".format(BASE_URL, e))
    except requests.exceptions.ProxyError as e:
        pytest.fail("Proxy error at {} — server reachable but proxy broken: {}".format(BASE_URL, e))
    except requests.exceptions.ConnectionError:
        pytest.skip("Server not reachable at {}".format(BASE_URL))
    except requests.exceptions.RequestException as e:
        pytest.fail("Unexpected request error (server may be misconfigured): {}".format(e))
    assert resp.status_code == 200, "POST /workflows-cell-based returned {}: {}".format(
        resp.status_code, resp.text
    )
    try:
        data = resp.json()
    except ValueError:
        pytest.fail(
            "POST /workflows-cell-based returned non-JSON body: {}".format(resp.text[:500])
        )
    assert "id" in data, "Response body missing 'id': {}".format(data)
    return data


@pytest.fixture(scope="module")
def created_workflow():
    """Full creation response for plan-reading tests; skips dependent tests if server unreachable."""
    yield _post_workflow_or_skip()


@pytest.fixture(scope="module")
def workflow_id(created_workflow):
    """Workflow ID derived from created_workflow, shared by plan-reading tests."""
    return created_workflow["id"]


@pytest.fixture(scope="module")
def execution_workflow_id():
    """Separate workflow for test_execute_stream. A second POST is intentional: execution
    mutates plan status and cell outputs, which would make test_get_workflow_plan
    non-deterministic if both tests shared the same workflow."""
    data = _post_workflow_or_skip()
    yield data["id"]


def test_create_cell_based_workflow(created_workflow):
    """Guards that POST /workflows-cell-based returns a well-formed response with id, execution_mode, and a non-empty plan."""
    assert created_workflow.get("id"), "Response missing 'id'"
    assert created_workflow.get("execution_mode") == "cell_based", (
        "Expected execution_mode='cell_based', got {!r}".format(
            created_workflow.get("execution_mode")
        )
    )
    plan = created_workflow.get("plan") or {}
    assert plan.get("total_cells", 0) > 0, "Planner produced an empty plan — no cells to execute"


async def test_get_workflow_plan(workflow_id: str):
    """Guards that GET /workflows/{id}/plan returns a complete plan with well-formed cells (name, description, io contract, tools)."""
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                "{}/workflows/{}/plan".format(API_BASE, workflow_id),
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                if response.status != 200:
                    error_text = await response.text()
                    pytest.fail("GET /plan returned {}: {}".format(response.status, error_text))
                data = await response.json()
                assert data.get("id"), "Plan missing 'id'"
                assert isinstance(data.get("cells"), list), "Plan 'cells' is not a list"
                assert len(data["cells"]) > 0, "Plan cells list is empty"
                for cell in data["cells"]:
                    cid = cell.get("id", "?")
                    assert cell.get("name"), "Cell {} missing 'name'".format(cid)
                    assert cell.get("description"), "Cell {} missing 'description'".format(cid)
                    assert isinstance(cell.get("inputs_required"), list), (
                        "Cell {} 'inputs_required' is not a list".format(cid)
                    )
                    assert isinstance(cell.get("outputs_produced"), list), (
                        "Cell {} 'outputs_produced' is not a list".format(cid)
                    )
                    assert isinstance(cell.get("paradigm_tools_used"), list), (
                        "Cell {} 'paradigm_tools_used' is not a list".format(cid)
                    )
    except aiohttp.ClientError as e:
        pytest.fail("Request error during GET /plan ({}): {}".format(type(e).__name__, e))
    except TimeoutError:
        pytest.fail("GET /plan timed out after 30 s")


async def test_execute_stream(execution_workflow_id: str):
    """Guards that execute-stream emits workflow_completed; fails loudly on workflow_failed or timeout."""
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                "{}/workflows/{}/execute-stream".format(API_BASE, execution_workflow_id),
                json={"user_input": "What are the latest developments in AI?", "stream": True},
                timeout=aiohttp.ClientTimeout(total=300),
            ) as response:
                if response.status != 200:
                    error_text = await response.text()
                    pytest.fail("execute-stream returned {}: {}".format(response.status, error_text))

                completed = False
                async for raw_line in response.content:
                    try:
                        line = raw_line.decode("utf-8").strip()
                    except UnicodeDecodeError as e:
                        pytest.fail("Non-UTF-8 byte in SSE stream: {}".format(e))
                    if not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if not payload:
                        continue
                    try:
                        event = json.loads(payload)
                    except json.JSONDecodeError:
                        pytest.fail("Unparseable SSE data line: {!r}".format(line))
                    if not isinstance(event, dict):
                        pytest.fail("SSE data line is not a JSON object: {!r}".format(line))

                    event_type = event.get("type", "unknown")
                    if event_type == "workflow_completed":
                        completed_cells = event.get("completed_cells", 0)
                        assert completed_cells > 0, (
                            "workflow_completed with completed_cells={}; all cells failed".format(
                                completed_cells
                            )
                        )
                        completed = True
                        break
                    elif event_type == "workflow_failed":
                        pytest.fail("Workflow execution failed: {}".format(event.get("error")))
                    elif event_type == "error":
                        pytest.fail("Stream error event: {}".format(event.get("error")))

                if not completed:
                    pytest.fail("SSE stream closed without a workflow_completed event")

    except aiohttp.ClientError as e:
        pytest.fail("Request error during execute-stream ({}): {}".format(type(e).__name__, e))
    except TimeoutError:
        pytest.fail("execute-stream timed out after 300 s")


def test_modules_importable():
    """Guards that all cell-based modules are importable — catches missing deps or circular imports."""
    try:
        from api.workflow.cell.planner import WorkflowPlanner  # noqa: F401
        from api.workflow.cell.generator import CellCodeGenerator  # noqa: F401
        from api.workflow.cell.executor import CellExecutor  # noqa: F401
        from api.workflow.models import WorkflowCell, WorkflowPlan, CellStatus  # noqa: F401
        from api.models import CellResponse, WorkflowPlanResponse, CellBasedWorkflowResponse  # noqa: F401
    except Exception as e:
        pytest.fail("Import failed — missing module, circular import, or syntax error: {}".format(e))
