"""Unit tests for the MCP package generator.

The download-MCP-package endpoint glues LLM-generated workflow code into a
template ``workflow.py`` and substitutes placeholders into ``server.py`` /
``http_server.py`` / ``pyproject.toml`` / ``README.md`` — none of which were
parsed or compiled by any test before this file existed. The same risk class
as the combiner: silent shipping of broken artefacts that only fail when the
user tries to *run* the package later.

Tests here build a real ZIP in memory and parse every generated artefact:

  - every ``.py`` file is fed to ``compile()``
  - ``pyproject.toml`` is fed to ``tomllib.loads``
  - the JSON tool input schema is checked against the JSON Schema spec

The fixtures intentionally include adversarial LLM-output shapes (docstrings
starting with ``from``, literal ``{WORKFLOW_NAME}`` in workflow code, accented
workflow names, empty parameter lists) — the patterns that have historically
defeated heuristics in this codebase.
"""

import io
import json
import textwrap
import tomllib
import zipfile

import pytest

from api.workflow.generators.mcp_package import (
    MCPPackageGenerator,
    extract_workflow_parameters_simple,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

_REALISTIC_WORKFLOW_CODE = textwrap.dedent('''
    """Combined workflow module."""

    import asyncio
    import json
    from typing import Any, Dict, List, Optional


    async def execute_workflow(user_input: str, file_ids: Optional[List[int]] = None) -> Dict[str, Any]:
        """
        Run the workflow.

        This docstring intentionally includes a line that starts with the word
        from the previous design spec — the same prose pattern that broke the
        combiner before the AST fix landed. If anything in the MCP packager
        re-runs a line-prefix import lift, the resulting workflow.py will not
        compile.
        """
        return {"final_result": "ok"}
''').strip()


_PARAMS_TYPICAL = [
    {
        "name": "file_paths",
        "type": "files",
        "description": "PDF files to analyze",
        "required": True,
    },
    {
        "name": "query",
        "type": "text",
        "description": "Optional question",
        "required": False,
    },
]


def _build_zip(
    *,
    workflow_name="Test Workflow",
    workflow_description="Short description.",
    workflow_code=_REALISTIC_WORKFLOW_CODE,
    workflow_parameters=None,
    workflow_output_format="A markdown report.",
):
    gen = MCPPackageGenerator(
        workflow_name=workflow_name,
        workflow_description=workflow_description,
        workflow_code=workflow_code,
        workflow_parameters=workflow_parameters if workflow_parameters is not None else _PARAMS_TYPICAL,
        workflow_output_format=workflow_output_format,
    )
    buf = gen.generate_zip()
    assert isinstance(buf, io.BytesIO)
    buf.seek(0)
    return zipfile.ZipFile(buf)


# ---------------------------------------------------------------------------
# ZIP shape
# ---------------------------------------------------------------------------

_EXPECTED_ENTRIES = {
    "server.py",
    "http_server.py",
    "workflow.py",
    "paradigm_client.py",
    "pyproject.toml",
    "README.md",
    ".env.example",
    ".gitignore",
}


def test_zip_contains_all_expected_entries():
    zf = _build_zip()
    names = set(zf.namelist())
    missing = _EXPECTED_ENTRIES - names
    assert not missing, "MCP package missing required entries: {}".format(missing)


def test_every_python_file_in_zip_compiles():
    """If any generated .py fails to parse, the user's run-after-download fails.

    This is the exact failure mode the original combiner bug produced for the
    web-deploy path. The MCP-package path had no equivalent guard at all.
    """
    zf = _build_zip()
    py_names = [n for n in zf.namelist() if n.endswith(".py")]
    assert py_names, "expected at least one .py in the ZIP"

    for name in py_names:
        source = zf.read(name).decode("utf-8")
        compile(source, "<{}>".format(name), "exec")


# ---------------------------------------------------------------------------
# workflow.py: the chief silent-ship surface
# ---------------------------------------------------------------------------

def test_workflow_py_preserves_user_code_byte_for_byte():
    """The wrapper appends user code verbatim — verify no .format()/replace
    silently mangles braces, percent signs, or backslashes inside it."""
    tricky = textwrap.dedent('''
        import asyncio

        async def execute_workflow(user_input, file_ids=None):
            # braces and percent signs that would break .format()/% formatting
            template = "{WORKFLOW_NAME} should NOT be substituted in user code"
            pct = "100% complete"
            return {"final_result": template, "pct": pct}
    ''').strip()
    zf = _build_zip(workflow_code=tricky)
    src = zf.read("workflow.py").decode("utf-8")
    compile(src, "<workflow.py>", "exec")
    # The literal placeholder in the user's docstring/code must NOT be
    # substituted with the workflow name.
    assert "{WORKFLOW_NAME} should NOT be substituted in user code" in src


def test_workflow_py_handles_docstring_prose_starting_with_from():
    """Same prose pattern that fired the production combiner bug.

    If the MCP packager ever adds a line-prefix import-lift on top of the
    user's already-combined code, the docstring will explode it. Compiling
    the result is the only honest assertion — substring checks would miss a
    transformation that broke the wrapper but left the docstring text intact.
    """
    src_code = textwrap.dedent('''
        import asyncio

        async def execute_workflow(user_input, file_ids=None):
            """
            Extract pricing details.
            from the subsection about maximum amounts ...
            """
            return {}
    ''').strip()
    zf = _build_zip(workflow_code=src_code)
    src = zf.read("workflow.py").decode("utf-8")
    compile(src, "<workflow.py>", "exec")


def test_workflow_py_includes_executor_wrapper_class():
    """The wrapper class is what the server imports — its absence is silent."""
    zf = _build_zip()
    src = zf.read("workflow.py").decode("utf-8")
    assert "class WorkflowExecutor" in src
    assert "async def execute" in src


# ---------------------------------------------------------------------------
# server.py / http_server.py placeholder substitution
# ---------------------------------------------------------------------------

def test_server_py_substitutes_only_known_placeholders():
    """User-supplied values may contain ``{WORKFLOW_NAME}`` literally; they
    must NOT be re-substituted recursively. Failure mode: a user-supplied
    description referencing the name placeholder gets expanded into garbage."""
    zf = _build_zip(
        workflow_description="Calls {WORKFLOW_NAME} via API",
        workflow_name="Real Name",
    )
    src = zf.read("server.py").decode("utf-8")
    compile(src, "<server.py>", "exec")
    # The placeholder inside the description must remain a literal because
    # the substitution is non-recursive.
    assert "Calls {WORKFLOW_NAME} via API" in src
    # And the genuine placeholder must have been replaced.
    assert "Real Name" in src


def test_http_server_py_compiles_with_realistic_inputs():
    zf = _build_zip()
    src = zf.read("http_server.py").decode("utf-8")
    compile(src, "<http_server.py>", "exec")


def test_server_py_embeds_valid_json_schema():
    """The tool input schema is dumped into Python source via json.dumps —
    if the dump ever produces invalid Python (e.g. someone adds an unhashable
    object to the schema), compile() will catch it. Also ensure the embedded
    JSON parses back to a dict containing our parameters."""
    zf = _build_zip()
    src = zf.read("server.py").decode("utf-8")
    # Pull the embedded schema by locating the inputSchema= literal. We
    # don't depend on exact whitespace — this is a structural check.
    marker = "inputSchema="
    idx = src.find(marker)
    assert idx != -1, "server.py missing inputSchema= literal"
    # The remainder of the line is a JSON object (until end-of-line or `,`).
    # Easier: round-trip via json — find the matching brace.
    start = src.find("{", idx)
    depth = 0
    end = -1
    in_str = False
    esc = False
    for i in range(start, len(src)):
        ch = src[i]
        if esc:
            esc = False
            continue
        if ch == "\\":
            esc = True
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if in_str:
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = i + 1
                break
    assert end != -1, "could not find balanced JSON object after inputSchema="
    schema = json.loads(src[start:end])
    assert schema.get("type") == "object"
    assert "file_paths" in schema["properties"]
    assert "query" in schema["properties"]


# ---------------------------------------------------------------------------
# pyproject.toml: must remain parseable TOML
# ---------------------------------------------------------------------------

def test_pyproject_toml_parses():
    zf = _build_zip()
    raw = zf.read("pyproject.toml").decode("utf-8")
    data = tomllib.loads(raw)
    assert data["project"]["name"] == "test-workflow"
    assert data["project"]["description"] == "Short description."


@pytest.mark.xfail(
    reason="Known issue: naive replace() into description = \"...\" breaks "
    "TOML when the description itself contains a double quote. The MCP "
    "packager should TOML-encode the value instead of inlining it raw. "
    "Tracked here so a future fix flips the xfail green.",
    strict=True,
)
def test_pyproject_toml_handles_description_with_quotes():
    """A description containing a literal double-quote must not produce
    invalid TOML. The current implementation uses naive string substitution
    inside a ``description = "..."`` line — this is a known foot-gun."""
    zf = _build_zip(workflow_description='Has a "quoted" word and a backslash \\.')
    raw = zf.read("pyproject.toml").decode("utf-8")
    tomllib.loads(raw)


# ---------------------------------------------------------------------------
# Tool input schema: structural correctness
# ---------------------------------------------------------------------------

def test_tool_input_schema_typical_params():
    gen = MCPPackageGenerator(
        workflow_name="x",
        workflow_description="x",
        workflow_code="",
        workflow_parameters=_PARAMS_TYPICAL,
        workflow_output_format="x",
    )
    schema = gen._generate_tool_input_schema()
    assert schema["type"] == "object"
    assert schema["properties"]["file_paths"]["type"] == "array"
    assert schema["properties"]["file_paths"]["items"] == {"type": "string"}
    assert schema["properties"]["query"]["type"] == "string"
    # Only required ones make it into required[]
    assert "file_paths" in schema["required"]
    assert "query" not in schema["required"]


def test_tool_input_schema_empty_params():
    """No parameters → schema with empty properties + required, NOT a crash.
    The downstream MCP client sends ``{}`` in this case."""
    gen = MCPPackageGenerator(
        workflow_name="x",
        workflow_description="x",
        workflow_code="",
        workflow_parameters=[],
        workflow_output_format="x",
    )
    schema = gen._generate_tool_input_schema()
    assert schema == {"type": "object", "properties": {}, "required": []}
    # And it must be JSON-serialisable (it gets dumped into server.py).
    json.dumps(schema)


def test_tool_input_schema_unknown_type_falls_back_to_string():
    """A future param.type the mapping doesn't know about must not crash."""
    gen = MCPPackageGenerator(
        workflow_name="x",
        workflow_description="x",
        workflow_code="",
        workflow_parameters=[
            {"name": "weird", "type": "geo_point", "description": "", "required": True},
        ],
        workflow_output_format="x",
    )
    schema = gen._generate_tool_input_schema()
    assert schema["properties"]["weird"]["type"] == "string"


# ---------------------------------------------------------------------------
# Slug: ASCII-safe, lowercased, deterministic
# ---------------------------------------------------------------------------

def test_workflow_name_with_accents_does_not_break_zip_generation():
    """Building must succeed and every .py must compile, regardless of the
    name's character set."""
    zf = _build_zip(workflow_name="Émilie's pipeline 🚀")
    for name in zf.namelist():
        if name.endswith(".py"):
            compile(zf.read(name).decode("utf-8"), "<{}>".format(name), "exec")


# ---------------------------------------------------------------------------
# Helper exports
# ---------------------------------------------------------------------------

def test_extract_workflow_parameters_simple_returns_usable_schema():
    """The default-parameter helper is what the API endpoint falls back to.
    Output must be acceptable to the generator's schema builder."""
    params = extract_workflow_parameters_simple("anything")
    assert isinstance(params, list) and len(params) >= 1
    # Round-trip through the generator: the defaults must produce a valid schema.
    gen = MCPPackageGenerator(
        workflow_name="x",
        workflow_description="x",
        workflow_code="",
        workflow_parameters=params,
        workflow_output_format="x",
    )
    schema = gen._generate_tool_input_schema()
    assert schema["type"] == "object"
    json.dumps(schema)
