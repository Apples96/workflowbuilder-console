"""Unit tests for CellCodeGenerator's prompt-building safety.

Designed to catch the class of bug where a contributor adds a literal `{...}`
to the f-style format template of `_build_user_message` without escaping it
to `{{...}}`. The bug observed in production:

    "5. ... they may contain { } that break .format()"

is parsed by `str.format` as a placeholder named `' '` (single space) and
raises `KeyError(' ')` before any LLM call. This test scans the rendered
prompt for that failure shape and parametrises across adversarial inputs to
confirm the template tolerates user-supplied braces in workflow descriptions
and cell metadata.
"""

import string

import pytest

from api.workflow.cell.generator import CellCodeGenerator
from api.workflow.models import CellStatus, WorkflowCell


def _make_generator() -> CellCodeGenerator:
    """Build a CellCodeGenerator without instantiating the Anthropic client.

    `_build_user_message` doesn't touch the client, so we skip __init__ to
    keep this test offline and deterministic.
    """
    return CellCodeGenerator.__new__(CellCodeGenerator)


def _make_cell(**overrides) -> WorkflowCell:
    """Build a minimal WorkflowCell, override fields per-test."""
    defaults = dict(
        id="c1",
        step_number=1,
        name="Document Indexing Setup",
        description="Wait for embeddings, build mapping",
        layer=1,
        inputs_required=[],
        outputs_produced=["document_mapping"],
        status=CellStatus.PENDING,
    )
    defaults.update(overrides)
    return WorkflowCell(**defaults)


@pytest.mark.unit
def test_build_user_message_returns_string():
    """Smoke test: the format template renders without KeyError on plain inputs."""
    g = _make_generator()
    msg = g._build_user_message(
        cell=_make_cell(),
        available_context={},
        workflow_description="A simple workflow that uploads a document.",
    )
    assert isinstance(msg, str)
    assert len(msg) > 0


@pytest.mark.unit
@pytest.mark.parametrize(
    "workflow_description",
    [
        "plain description with no braces",
        # Real-world failure trigger: a URL with a templated placeholder.
        "Call https://api.example.com/search?q={nom_commercial}",
        # The exact pattern that broke production: literal { } as documentation.
        "they may contain { } that break .format()",
        # Doubled braces in user input.
        "JSON example: {{\"key\": \"value\"}}",
        # Only one open or close (malformed but still must not crash).
        "missing close { brace",
        "missing open } brace",
        # Unicode + braces.
        "Recherche d'entreprise pour {entreprise}",
    ],
    ids=[
        "plain",
        "named-placeholder",
        "literal-spaced-braces",
        "doubled-braces",
        "open-only",
        "close-only",
        "unicode-placeholder",
    ],
)
def test_build_user_message_tolerates_braces_in_workflow_description(workflow_description):
    """Adversarial inputs in the workflow_description value must NOT cause format errors.

    The bug we hit was in the TEMPLATE (literal { } between placeholder
    names). This parametrisation locks down the OTHER failure mode: a future
    change that inadvertently double-applies .format() to a value, or a
    template that interpolates a value somewhere that gets re-formatted.
    """
    g = _make_generator()
    msg = g._build_user_message(
        cell=_make_cell(),
        available_context={},
        workflow_description=workflow_description,
    )
    # Value should round-trip into the rendered prompt unchanged.
    assert workflow_description in msg


@pytest.mark.unit
@pytest.mark.parametrize(
    "cell_kwargs",
    [
        {"description": "Plain description"},
        {"description": "URL with {placeholder}"},
        {"description": "literal { } in description"},
        {"name": "Cell with {weird} name"},
        {"inputs_required": ["var_with_{brace}"]},
        {"outputs_produced": ["output_{x}"]},
    ],
    ids=[
        "plain-desc",
        "named-placeholder-desc",
        "spaced-braces-desc",
        "named-placeholder-name",
        "braces-in-input-name",
        "braces-in-output-name",
    ],
)
def test_build_user_message_tolerates_braces_in_cell_metadata(cell_kwargs):
    """Cell metadata fed by the planner must also pass through cleanly."""
    g = _make_generator()
    cell = _make_cell(**cell_kwargs)
    msg = g._build_user_message(
        cell=cell,
        available_context={"var_with_{brace}": "Any"},
        workflow_description="any workflow",
    )
    assert isinstance(msg, str)
    assert len(msg) > 0


@pytest.mark.unit
def test_build_user_message_template_has_only_known_placeholders():
    """Static guard: every {token} in the rendered output must be either
    one of the known named-placeholder slots OR a literal that was meant to
    pass through (in which case the test should be updated explicitly).

    Catches: a future contributor adding a new {something} reference to the
    docstring or instructions section without realising it'll be parsed by
    str.format.
    """
    g = _make_generator()
    g._build_user_message(
        cell=_make_cell(),
        available_context={},
        workflow_description="WORKFLOW_DESC_MARKER",
    )

    # str.Formatter walks the format spec the same way str.format does, so
    # parsing the RENDERED prompt for any remaining {…} groups would fall
    # over because the original placeholders have been substituted away.
    # Instead, parse the SOURCE template directly and check every parsed
    # field name is either: (a) a known placeholder we substitute, or
    # (b) escaped as {{ }} (which the parser surfaces as field_name == "").
    import inspect
    import re

    source = inspect.getsource(CellCodeGenerator._build_user_message)
    # Find the multi-line """...""".format(...) block — its content is the
    # template literal we must vet.
    template_match = re.search(r'message\s*=\s*"""(.*?)"""\.format\(', source, re.DOTALL)
    assert template_match, (
        "could not locate the format template in _build_user_message; "
        "if you refactored it, update this test to point at the new template"
    )
    template = template_match.group(1)

    known_names = {
        "workflow_description",
        "cell_name",
        "cell_description",
        "step_number",
        "tools",
        "inputs",
        "outputs",
    }

    parsed = list(string.Formatter().parse(template))
    seen_names = set()
    for literal_text, field_name, format_spec, conversion in parsed:
        if field_name is None:
            # Plain literal segment, no placeholder. (Doubled braces also
            # surface here as literal text in literal_text.)
            continue
        if field_name == "":
            # Empty field name = positional placeholder ({}). Not used here;
            # if it appears it's a bug. Note: doubled braces ({{ }}) do NOT
            # produce empty-name fields — they show up only in literal_text.
            pytest.fail(
                "Found a positional {{}} placeholder in the format template. "
                "Either name it explicitly or escape literal braces as {{{{ }}}}."
            )
        seen_names.add(field_name)

    unknown = seen_names - known_names
    assert not unknown, (
        "Unknown placeholder(s) in _build_user_message template: {}. "
        "Either add them as kwargs to .format(...), or escape literal braces "
        "in the docstring as {{ }}.".format(sorted(unknown))
    )


# ---------------------------------------------------------------------------
# _extract_code: same risk class as the combiner — heuristic post-processing
# of LLM output. Tests pin the contract: regardless of the wrapper shape, the
# extracted code must (a) compile and (b) define ``async def execute_cell``.
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_extract_code_strips_python_fenced_block():
    g = _make_generator()
    raw = (
        "Here's the code:\n\n"
        "```python\n"
        "import asyncio\n"
        "async def execute_cell(context):\n"
        "    return {}\n"
        "```\n"
    )
    code = g._extract_code(raw)
    assert "import asyncio" in code
    assert "async def execute_cell" in code
    # No leading prose, no trailing fence.
    assert not code.startswith("Here's")
    assert "```" not in code


@pytest.mark.unit
def test_extract_code_picks_block_containing_execute_cell():
    """When multiple ```python``` blocks exist, the one defining
    ``execute_cell`` must win — not the first or the largest. A regression
    that just picks the first block would silently return helper code."""
    g = _make_generator()
    raw = (
        "First, here are the imports:\n\n"
        "```python\n"
        "# helper module — much longer than the real cell\n"
        "import asyncio\n"
        "import json\n"
        "import logging\n"
        "import re\n"
        "logger = logging.getLogger(__name__)\n"
        "```\n\n"
        "Now the cell:\n\n"
        "```python\n"
        "import asyncio\n"
        "async def execute_cell(context):\n"
        "    return {}\n"
        "```\n"
    )
    code = g._extract_code(raw)
    assert "async def execute_cell" in code
    # Confirm we picked the SECOND block, not just got lucky.
    assert "logger = logging.getLogger" not in code


@pytest.mark.unit
def test_extract_code_handles_unclosed_fence():
    """If the LLM's output is truncated mid-block (no closing fence), the
    extractor must still salvage what it can without an IndexError."""
    g = _make_generator()
    raw = (
        "```python\n"
        "import asyncio\n"
        "async def execute_cell(context):\n"
        "    return {}\n"
        # Note: no trailing ```
    )
    # Must not raise; must surface the code body.
    code = g._extract_code(raw)
    assert "async def execute_cell" in code
    assert "import asyncio" in code


@pytest.mark.unit
def test_extract_code_strips_leading_prose_then_finds_imports():
    """The ``re.search(r'^(import |from )')`` fallback path: prose before
    code, no fences. This is the same prose-detection class as the combiner
    bug — adversarial but realistic for stricter prompts."""
    g = _make_generator()
    raw = (
        "Sure, here is the code without code fences:\n\n"
        "import asyncio\n"
        "from typing import Dict, Any\n\n"
        "async def execute_cell(context: Dict[str, Any]):\n"
        "    return {}\n"
    )
    code = g._extract_code(raw)
    # The prose must be gone and the code must compile.
    assert "Sure, here is" not in code
    assert "import asyncio" in code
    compile(code, "<extracted>", "exec")


@pytest.mark.unit
def test_extract_code_rewrites_sync_def_to_async():
    """A sync ``def execute_cell`` slips past validation because the rewrite
    is unconditional. Verify the rewrite still happens — a regression that
    deletes the rewrite would re-introduce the validation-fails-after-extract
    failure mode."""
    g = _make_generator()
    raw = (
        "import asyncio\n"
        "def execute_cell(context):\n"
        "    return {}\n"
    )
    code = g._extract_code(raw)
    assert "async def execute_cell(" in code
    assert "def execute_cell(" in code  # async still contains "def"
    # Code must compile after rewrite.
    compile(code, "<extracted>", "exec")


# ---------------------------------------------------------------------------
# _validate_code: the last gate before a cell's code is committed to the plan.
# Mis-validation here lets broken code through to the combiner, which is the
# entry point for the bug class that just shipped.
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_validate_code_accepts_well_formed_async_cell():
    g = _make_generator()
    code = (
        "import asyncio\n"
        "async def execute_cell(context):\n"
        "    return {}\n"
    )
    result = g._validate_code(code)
    assert result["valid"] is True
    assert result["error"] is None


@pytest.mark.unit
def test_validate_code_rejects_syntax_error_with_line_pointer():
    g = _make_generator()
    bad = "import asyncio\nasync def execute_cell(:\n    return {}\n"
    result = g._validate_code(bad)
    assert result["valid"] is False
    # Error must include a line pointer so the retry path can show it back to
    # Claude. A regression that drops the lineno would yield generic feedback.
    assert "Syntax error at line" in result["error"]


@pytest.mark.unit
def test_validate_code_rejects_missing_execute_cell():
    g = _make_generator()
    code = "import asyncio\n\nasync def something_else(context):\n    return {}\n"
    result = g._validate_code(code)
    assert result["valid"] is False
    assert "execute_cell" in result["error"]


@pytest.mark.unit
def test_validate_code_rejects_missing_asyncio_import():
    """Generated cells run inside ``execute_cell`` with asyncio.gather batches
    upstream. Missing the import surfaces only at runtime; this guard keeps it
    a generation-time validation error so the retry path can fix it."""
    g = _make_generator()
    code = "async def execute_cell(context):\n    return {}\n"
    result = g._validate_code(code)
    assert result["valid"] is False
    assert "asyncio" in result["error"]
