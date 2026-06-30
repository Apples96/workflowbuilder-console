"""Unit tests for ``api/workflow/executable.py``.

This module is the single chokepoint between a saved cell plan and the live
gateways (web and MCP). A bug here means deploy succeeds, the user clicks
something, and the workflow blows up at first execution. Coverage targets:

  - ``compile_workflow``: caches by ``code_hash``; recompiles when the source
    changes; wraps every compile/exec failure in a clean ``ValueError``;
    rejects modules that don't define ``execute_workflow``.
  - ``build_combined_code``: prefers the workflow's pre-combined
    ``generated_code``; falls back to combining cells from the plan; raises
    informative errors when the plan is missing or empty.
  - ``slugify``: cell-and-URL safe; deterministic.
"""

import textwrap

import pytest

from api.workflow import executable
from api.workflow.executable import (
    build_combined_code,
    compile_workflow,
    slugify,
)
from api.workflow.models import (
    CellStatus,
    Workflow,
    WorkflowCell,
    WorkflowPlan,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Test scaffolding
# ---------------------------------------------------------------------------

# A combined-style script that defines ``execute_workflow`` — what the
# combiner produces in real deployments (minus all the cell helpers).
_VALID_COMBINED_CODE = textwrap.dedent('''
    """Generated workflow."""

    import asyncio
    from typing import Any, Dict, List, Optional


    async def execute_workflow(
        user_input: str,
        file_ids: Optional[List[int]] = None,
    ) -> Dict[str, Any]:
        return {"final_result": "ok", "input_seen": user_input}
''').strip()


def _make_workflow(*, generated_code=None, name="W1", description="A workflow"):
    wf = Workflow(name=name, description=description)
    wf.generated_code = generated_code
    return wf


def _make_cell(*, code, step=1, name="cell-1"):
    return WorkflowCell(
        workflow_id="ignored",
        step_number=step,
        name=name,
        description="x",
        layer=step,
        sublayer_index=1,
        depends_on=[],
        inputs_required=[],
        outputs_produced=["result"],
        paradigm_tools_used=[],
        generated_code=code,
        status=CellStatus.COMPLETED,
    )


@pytest.fixture(autouse=True)
def _reset_compile_cache_and_env(monkeypatch):
    """Each test gets a clean cache + a guaranteed LIGHTON_API_KEY.

    The combined code's top-level guard raises if the env var is unset, and
    our test workflows go through ``exec()`` which evaluates that guard.
    """
    monkeypatch.setenv("LIGHTON_API_KEY", "test-key-not-used")
    executable._COMPILE_CACHE.clear()
    yield
    executable._COMPILE_CACHE.clear()


@pytest.fixture
def fake_executor(monkeypatch):
    """Replace the module-level ``workflow_executor`` with an in-memory stand-in.

    ``build_combined_code`` calls ``.get_workflow`` and ``.get_workflow_plan``
    on the real executor (which talks to Redis or in-process state, depending
    on the deployment). Mocking it lets us drive every branch deterministically.
    """
    class _FakeExecutor:
        def __init__(self):
            self.workflows = {}
            self.plans = {}

        def get_workflow(self, workflow_id):
            return self.workflows.get(workflow_id)

        def get_workflow_plan(self, workflow_id):
            return self.plans.get(workflow_id)

    fake = _FakeExecutor()
    monkeypatch.setattr(executable, "workflow_executor", fake)
    return fake


# ---------------------------------------------------------------------------
# slugify
# ---------------------------------------------------------------------------

def test_slugify_lowercases_and_strips_specials():
    assert slugify("My Workflow!") == "my-workflow"
    assert slugify("DC4 + RIB / BOAMP") == "dc4-rib-boamp"


def test_slugify_falls_back_for_empty_input():
    assert slugify("") == "workflow"
    assert slugify("!!!") == "workflow"
    assert slugify(None) == "workflow"  # type: ignore[arg-type]


def test_slugify_caps_length_at_60():
    assert len(slugify("x" * 200)) == 60


# ---------------------------------------------------------------------------
# build_combined_code
# ---------------------------------------------------------------------------

def test_build_combined_code_prefers_pre_combined_generated_code(fake_executor):
    wf = _make_workflow(generated_code=_VALID_COMBINED_CODE)
    fake_executor.workflows["wf-1"] = wf

    code, returned_wf = build_combined_code("wf-1")
    assert code == _VALID_COMBINED_CODE
    assert returned_wf is wf


def test_build_combined_code_falls_back_to_combining_cells(fake_executor):
    """When ``generated_code`` is missing, the executable layer must call
    into ``combine_workflow_cells`` to build a fresh combined script from
    the cell plan. Catches a regression where this path is silently bypassed."""
    cell_code = textwrap.dedent('''
        import asyncio
        from typing import Dict, Any

        async def execute_cell(context: Dict[str, Any]) -> Dict[str, Any]:
            return {"result": "ok"}
    ''').strip()
    wf = _make_workflow(generated_code=None)
    fake_executor.workflows["wf-2"] = wf
    fake_executor.plans["wf-2"] = WorkflowPlan(
        workflow_id="wf-2",
        cells=[_make_cell(code=cell_code)],
    )

    code, _ = build_combined_code("wf-2")
    assert "async def execute_workflow" in code
    # Must have actually merged the cell's logic, not returned the cell verbatim.
    assert "async def cell_" in code
    # And the result must compile (this is the combiner's invariant; check it
    # again here so the test fails fast on a regression even if the combiner
    # tests pass).
    compile(code, "<combined>", "exec")


def test_build_combined_code_raises_for_unknown_workflow(fake_executor):
    with pytest.raises(ValueError, match="Workflow not found"):
        build_combined_code("missing")


def test_build_combined_code_raises_when_plan_has_no_cells(fake_executor):
    wf = _make_workflow(generated_code=None)
    fake_executor.workflows["wf-3"] = wf
    fake_executor.plans["wf-3"] = WorkflowPlan(workflow_id="wf-3", cells=[])

    with pytest.raises(ValueError, match="no plan with cells"):
        build_combined_code("wf-3")


def test_build_combined_code_raises_when_no_cell_has_code(fake_executor):
    wf = _make_workflow(generated_code=None)
    fake_executor.workflows["wf-4"] = wf
    fake_executor.plans["wf-4"] = WorkflowPlan(
        workflow_id="wf-4",
        cells=[_make_cell(code=None)],
    )

    with pytest.raises(ValueError, match="no generated code"):
        build_combined_code("wf-4")


# ---------------------------------------------------------------------------
# compile_workflow
# ---------------------------------------------------------------------------

def test_compile_workflow_returns_callable_execute_workflow(fake_executor):
    wf = _make_workflow(generated_code=_VALID_COMBINED_CODE)
    fake_executor.workflows["wf-c1"] = wf

    compiled = compile_workflow("wf-c1")
    assert compiled.workflow_id == "wf-c1"
    assert callable(compiled.execute_workflow)
    assert compiled.workflow_name == "W1"
    assert compiled.workflow_description == "A workflow"


def test_compile_workflow_caches_by_code_hash(fake_executor):
    """Re-compiling the same workflow without code changes must hit the cache.

    We assert this via *namespace identity*: a recompile would build a fresh
    dict, so ``is`` returns False. This is the only honest signal — comparing
    ``compiled is compiled`` would be tautological.
    """
    wf = _make_workflow(generated_code=_VALID_COMBINED_CODE)
    fake_executor.workflows["wf-cache"] = wf

    first = compile_workflow("wf-cache")
    second = compile_workflow("wf-cache")
    assert first is second
    assert first.namespace is second.namespace


def test_compile_workflow_recompiles_when_code_hash_changes(fake_executor):
    """The cache key is the SHA-256 of the source. Mutating ``generated_code``
    on the workflow must force a fresh compile, otherwise edits to the
    workflow silently keep serving stale code."""
    wf = _make_workflow(generated_code=_VALID_COMBINED_CODE)
    fake_executor.workflows["wf-edit"] = wf

    first = compile_workflow("wf-edit")
    # Edit the code: append a no-op assignment so the hash changes.
    wf.generated_code = _VALID_COMBINED_CODE + "\n\n_v = 2\n"
    second = compile_workflow("wf-edit")

    assert first.code_hash != second.code_hash
    assert first.namespace is not second.namespace
    assert "_v" in second.namespace


def test_compile_workflow_wraps_syntax_errors_as_value_error(fake_executor):
    """Bad source must surface as ``ValueError``, not a raw ``SyntaxError``.
    The web gateway and MCP gateway both catch ``ValueError`` for user-facing
    error messages — a leaked ``SyntaxError`` becomes an HTTP 500."""
    wf = _make_workflow(generated_code="def execute_workflow(:\n    pass\n")
    fake_executor.workflows["wf-bad"] = wf

    with pytest.raises(ValueError, match="Failed to compile workflow code"):
        compile_workflow("wf-bad")


def test_compile_workflow_rejects_module_without_execute_workflow(fake_executor):
    """A combined script that compiles but does not define
    ``execute_workflow`` is useless to every downstream — must fail clean."""
    code_without_entry = textwrap.dedent('''
        import asyncio


        async def some_other_function():
            return None
    ''').strip()
    wf = _make_workflow(generated_code=code_without_entry)
    fake_executor.workflows["wf-noentry"] = wf

    with pytest.raises(ValueError, match="did not define execute_workflow"):
        compile_workflow("wf-noentry")


def test_compile_workflow_pins_paradigm_client_in_sys_modules(fake_executor):
    """Cell code does ``from paradigm_client import ParadigmClient``. The
    executable layer pre-pins this in ``sys.modules`` before exec(); a
    regression that drops the pin would leave the import unresolvable."""
    import sys

    wf = _make_workflow(generated_code=_VALID_COMBINED_CODE)
    fake_executor.workflows["wf-pin"] = wf

    # Even if something cleared the pin, compile_workflow must restore it.
    sys.modules.pop("paradigm_client", None)
    compile_workflow("wf-pin")
    assert "paradigm_client" in sys.modules
