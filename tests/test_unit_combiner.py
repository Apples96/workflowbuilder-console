"""Unit tests for the cell combiner.

Regression coverage for the deploy-web compile failure observed when a cell
docstring contains a line that *starts* with the word "from" (e.g.
"from the subsection about maximum amounts ..."). The previous heuristic
classified any stripped line beginning with ``from `` or ``import `` as a
top-level import and lifted it into the combined module's import block —
producing invalid Python and a SyntaxError at compile time.
"""

import ast
import textwrap

import pytest

from api.workflow.cell.combiner import (
    WorkflowCombiner,
    combine_workflow_cells,
)
from api.workflow.models import CellStatus, WorkflowCell, WorkflowPlan

pytestmark = pytest.mark.unit


def _cell_with_code(
    code: str, *, step: int = 1, name: str = "Test Cell"
) -> WorkflowCell:
    return WorkflowCell(
        workflow_id="wf-test",
        step_number=step,
        name=name,
        description="Unit test cell",
        layer=step,
        sublayer_index=1,
        depends_on=[],
        inputs_required=[],
        outputs_produced=["result"],
        paradigm_tools_used=[],
        generated_code=code,
        status=CellStatus.COMPLETED,
    )


def _plan(*cells: WorkflowCell) -> WorkflowPlan:
    return WorkflowPlan(workflow_id="wf-test", cells=list(cells))


def test_docstring_starting_with_from_is_not_lifted_into_imports():
    """A docstring line beginning with "from " must stay inside the function."""
    cell_code = textwrap.dedent('''
        import asyncio
        from typing import Dict, Any

        async def execute_cell(context: Dict[str, Any]) -> Dict[str, Any]:
            """
            Extract pricing information from DC4 section F.
            Specifically extract: taux de TVA, Montant maximum HT, Montant maximum TTC
            from the subsection about maximum amounts for direct payment.
            """
            return {"result": "ok"}
    ''').strip()

    combined = combine_workflow_cells(_plan(_cell_with_code(cell_code)))

    # Should compile cleanly — this is the actual user-facing failure mode.
    compile(combined, "<combined>", "exec")

    # Stronger than a substring check: parse the combined module and assert
    # no top-level ImportFrom node carries the docstring text as its module
    # name. A regression that mangled the import block but left the prose
    # somewhere lower in the file would slip past the substring assertion;
    # the AST check is robust to formatting changes.
    tree = ast.parse(combined)
    bad_modules = [
        node.module for node in tree.body if isinstance(node, ast.ImportFrom)
    ]
    for mod in bad_modules:
        assert mod is None or "subsection" not in mod, (
            "docstring prose ({!r}) was lifted into a top-level ImportFrom".format(mod)
        )


def test_real_imports_are_still_collected_at_top():
    """Sanity check: the AST-based path still hoists genuine imports."""
    cell_code = textwrap.dedent("""
        import asyncio
        from typing import Dict, Any
        import json

        async def execute_cell(context: Dict[str, Any]) -> Dict[str, Any]:
            data = json.dumps({"k": 1})
            return {"result": data}
    """).strip()

    combined = combine_workflow_cells(_plan(_cell_with_code(cell_code)))

    compile(combined, "<combined>", "exec")
    header = combined.split("async def cell_")[0]
    assert "import asyncio" in header
    assert "import json" in header
    assert "from typing import Dict, Any" in header


def test_unparseable_cell_falls_back_to_line_heuristic():
    """If a cell's own code does not parse, the combiner falls back gracefully.

    The fallback may itself produce non-compiling combined output; the post-
    combine syntax guard then surfaces a clear ``ValueError``. Either way,
    no opaque ``SyntaxError`` should leak to the caller.
    """
    # Trailing colon with no body — invalid Python on its own. The AST path
    # in ``_analyze_cell_code`` will fall back to the line-prefix heuristic.
    cell_code = "import asyncio\nasync def execute_cell(context):\n    if True:\n"

    with pytest.raises((ValueError,)) as excinfo:
        combine_workflow_cells(_plan(_cell_with_code(cell_code)))
    # The guard's error message includes a 1-indexed line pointer.
    assert "Combined workflow code did not parse" in str(excinfo.value)


def test_compile_guard_catches_invalid_combined_code():
    """The post-combine syntax guard fires on any non-compiling output.

    Covers the original deploy-web failure mode end-to-end: a cell whose
    *own* code parses but contains prose that defeats the line-prefix
    heuristic when the AST-based extractor isn't available. We simulate
    "AST extraction missed something" by passing prose that begins with
    ``from `` outside any string AND inside a syntactically valid script —
    here, an unparseable cell that forces the line-heuristic path AND
    contains the docstring landmine.
    """
    cell_code = (
        "import asyncio\n"
        "async def execute_cell(context):\n"
        "    msg = 'Extract values\\n"
        "from the next paragraph.'\n"
        "    if True:\n"  # trailing colon, no body — forces fallback path
    )
    with pytest.raises(ValueError, match="Combined workflow code did not parse"):
        combine_workflow_cells(_plan(_cell_with_code(cell_code)))


# ---------------------------------------------------------------------------
# Adversarial fixtures — the ways LLM-shaped docstrings tend to defeat
# heuristic parsers. Each one must produce a combined module that compiles.
# ---------------------------------------------------------------------------

_BASE_CELL = '''
    import asyncio
    from typing import Dict, Any

    async def execute_cell(context: Dict[str, Any]) -> Dict[str, Any]:
        """{docstring}"""
        return {{"result": "ok"}}
'''


@pytest.mark.parametrize(
    "docstring",
    [
        # Prose that begins with "from" or "import" — the original bug shape.
        "from the section above, extract every reference",
        "import the data we discussed earlier",
        # Multi-line docstring with several leading-keyword lines.
        "Extracts pricing.\nfrom section A\nimport reference table\nfor each item",
        # Looks like an as-import but is actually English.
        "from now on we expect a list of dicts",
        # Common French phrasing (this codebase is bilingual).
        "depuis la section précédente",
        # Sentinel words that aren't whitespace-tokenised the same as keywords.
        "  from  multiple sources  ",
        # Looks exactly like a real import line — but lives inside a docstring.
        "from typing import Dict",
    ],
)
def test_adversarial_docstring_does_not_break_combiner(docstring):
    """Property-style sweep: any docstring shape must yield compilable output.

    These are the patterns LLM-generated cell descriptions naturally produce.
    Each one defeated some version of a line-prefix heuristic in the past.
    """
    cell_code = textwrap.dedent(_BASE_CELL).format(docstring=docstring).strip()
    combined = combine_workflow_cells(_plan(_cell_with_code(cell_code)))
    compile(combined, "<combined>", "exec")


# ---------------------------------------------------------------------------
# _cell_name_to_function: must always emit a valid Python identifier.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "Normal Cell",
        "123 leading digits",  # would be invalid as identifier without prefix
        "déjà vu accents",  # non-ASCII regex strips
        "def for class",  # contains Python keywords
        "all special !@#$%",  # nothing left after strip
        "",  # empty
        "   ",  # whitespace only
        "trailing-dashes--",
        "x" * 200,  # very long
    ],
)
def test_cell_name_to_function_emits_valid_identifier(name):
    """``_cell_name_to_function`` is used to name the per-cell async fn in
    the combined module. The output must be a valid Python identifier even
    for adversarial cell names, otherwise the whole module fails to compile.
    """
    plan = WorkflowPlan(workflow_id="ignored", cells=[])
    combiner = WorkflowCombiner(plan)
    func_name = combiner._cell_name_to_function(name)
    # Valid identifier — would otherwise be a SyntaxError when emitted into
    # ``async def {func_name}(...)``.
    assert func_name.isidentifier(), (
        "produced non-identifier {!r} for input {!r}".format(func_name, name)
    )


def test_run_cell_with_trace_is_safe_under_asyncio_gather():
    """The per-cell trace shim must NOT race when ``asyncio.gather`` runs
    two cells concurrently in a parallel layer.

    Before the fix, ``_CURRENT_CELL_STDOUT`` was a module global mutated
    via ``global ... = None`` at cell teardown. Two cells gathered in
    parallel interleaved: cell B finished first and set the global to
    None, then cell A resumed and crashed with
    ``AttributeError: 'NoneType' object has no attribute 'getvalue'``
    on the final ``console_output`` capture. This regression pins the
    contextvar-based isolation that makes each ``asyncio`` task carry
    its own per-cell stdout buffer.
    """
    import asyncio
    from typing import Any, Dict, List, Optional

    plan = WorkflowPlan(workflow_id="ignored", cells=[])
    combiner = WorkflowCombiner(plan)
    helper_src = combiner._generate_helper_functions()

    # The helper snippet references Optional / List / Dict / Any from
    # typing without re-importing them; the real combined.py imports
    # them earlier in the module. Pre-bind them in the exec namespace.
    ns: Dict[str, Any] = {
        "Optional": Optional,
        "List": List,
        "Dict": Dict,
        "Any": Any,
    }
    exec(compile(helper_src, "<helpers>", "exec"), ns)

    run_cell = ns["_run_cell_with_trace"]
    cells_trace: List[Dict[str, Any]] = ns["CELLS_TRACE"]
    print_output = ns["print_output"]

    async def slow_cell(label: str):
        async def fn(context: Dict[str, Any]) -> Dict[str, Any]:
            # Yield twice so the two gathered tasks deterministically
            # interleave through both halves of their lifecycles.
            await asyncio.sleep(0)
            print_output(label + "-mid")
            await asyncio.sleep(0)
            return {label: "done"}

        return await run_cell(label, 2, "parallel", fn, {})

    async def main():
        return await asyncio.gather(slow_cell("A"), slow_cell("B"))

    results = asyncio.run(main())

    # Both cells completed with their own output dict.
    assert {k for r in results for k in r} == {"A", "B"}
    # Trace contains exactly two entries, one per cell, both completed.
    assert len(cells_trace) == 2
    assert sorted(e["name"] for e in cells_trace) == ["A", "B"]
    for e in cells_trace:
        assert e["status"] == "completed", e
        assert e["error"] is None
        own = e["name"] + "-mid"
        other = ("B" if e["name"] == "A" else "A") + "-mid"
        assert own in e["console_output"], e
        # Cell A must not see B's prints (and vice versa) — that would
        # mean the stdout buffer is shared across parallel tasks.
        assert other not in e["console_output"], (
            "parallel cell {!r} captured another cell's output: {!r}".format(
                e["name"], e["console_output"]
            )
        )
