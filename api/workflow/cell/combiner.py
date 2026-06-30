import ast
import re
import logging
from typing import List, Dict, Set
from dataclasses import dataclass

from ..models import WorkflowPlan, WorkflowCell

logger = logging.getLogger(__name__)


def _import_line_numbers(code: str):
    """Return ``(parsed_ok, line_numbers)`` for top-level import statements.

    ``line_numbers`` is the 1-indexed set of lines covered by ``ast.Import`` /
    ``ast.ImportFrom`` nodes at module scope. Using the AST prevents prose
    inside a docstring (e.g. "from the subsection ...") from being lifted
    into the imports section. ``parsed_ok`` is False when the cell source
    has its own SyntaxError, signalling the caller to fall back to a
    line-prefix heuristic.
    """
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return False, set()

    covered: Set[int] = set()
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            start = node.lineno
            end = getattr(node, "end_lineno", start) or start
            covered.update(range(start, end + 1))
    return True, covered


@dataclass
class CellCodeAnalysis:
    """Analysis of a single cell's code."""

    imports: Set[str]
    setup_code: List[str]
    core_logic: str
    output_variables: List[str]


class WorkflowCombiner:
    """Combines cell-based workflow code into a single clean workflow."""

    STANDARD_IMPORTS = {
        "import requests",
        "import json",
        "import asyncio",
        "import aiohttp",
        "import os",
        "import re",
        "import time",
        "from typing import Dict, Any, List, Optional, Tuple",
        "from datetime import datetime",
    }

    API_SETUP_PATTERNS = [
        r"PARADIGM_API_KEY\s*=",
        r"LIGHTON_API_KEY\s*=",
        r"API_BASE_URL\s*=",
        r"headers\s*=\s*\{[^}]*Authorization",
    ]

    def __init__(self, plan: WorkflowPlan, workflow_description: str = ""):
        self.plan = plan
        self.workflow_description = workflow_description
        self.cells_by_layer = plan.get_cells_by_layer()

    def combine(self) -> str:
        """Combine all cell codes into a single workflow string."""
        cell_analyses: Dict[str, CellCodeAnalysis] = {}
        all_imports: Set[str] = set()

        for cell in self.plan.cells:
            if cell.generated_code:
                analysis = self._analyze_cell_code(cell)
                cell_analyses[cell.id] = analysis
                all_imports.update(analysis.imports)

        # Build the combined workflow
        sections = []

        # 1. Module docstring
        sections.append(self._generate_module_docstring())

        # 2. Imports (deduplicated)
        sections.append(self._generate_imports_section(all_imports))

        # 3. API setup (single instance)
        sections.append(self._generate_api_setup_section())

        # 4. Helper functions
        sections.append(self._generate_helper_functions())

        # 5. Cell functions
        for cell in self.plan.cells:
            if cell.id in cell_analyses:
                sections.append(
                    self._generate_cell_function(cell, cell_analyses[cell.id])
                )

        # 6. Main execution function
        sections.append(self._generate_main_execution())

        # 7. Entry point
        sections.append(self._generate_entry_point())

        return "\n\n".join(filter(None, sections))

    def _analyze_cell_code(self, cell: WorkflowCell) -> CellCodeAnalysis:
        """Extract imports, setup code, and core logic from a cell."""
        code = cell.generated_code or ""
        lines = code.split("\n")

        # AST-derived line numbers for real top-level imports. Prevents prose
        # like "from the subsection..." inside a docstring from being lifted
        # into the imports section. Falls back to a line-prefix heuristic if
        # the cell code does not parse on its own.
        use_ast, ast_import_lines = _import_line_numbers(code)

        imports: Set[str] = set()
        setup_code: List[str] = []
        core_lines: List[str] = []
        in_imports = True

        for idx, line in enumerate(lines, start=1):
            stripped = line.strip()

            if not stripped or stripped.startswith("#"):
                if not in_imports:
                    core_lines.append(line)
                continue

            if use_ast:
                is_import = idx in ast_import_lines
            else:
                is_import = stripped.startswith("import ") or stripped.startswith(
                    "from "
                )

            if is_import:
                imports.add(stripped)
                continue

            in_imports = False
            is_setup = any(
                re.search(pattern, stripped) for pattern in self.API_SETUP_PATTERNS
            )

            if is_setup:
                setup_code.append(line)
            else:
                core_lines.append(line)

        while core_lines and not core_lines[0].strip():
            core_lines.pop(0)
        while core_lines and not core_lines[-1].strip():
            core_lines.pop()

        return CellCodeAnalysis(
            imports=imports,
            setup_code=setup_code,
            core_logic="\n".join(core_lines),
            output_variables=cell.outputs_produced,
        )

    def _generate_module_docstring(self) -> str:
        """Generate the module docstring."""
        total_layers = len(self.cells_by_layer)
        parallel_layers = sum(
            1 for cells in self.cells_by_layer.values() if len(cells) > 1
        )

        return '''"""
{description}

Auto-generated workflow with {total_cells} cells in {total_layers} layers.
{parallel_info}

Cells:
{cell_list}
"""'''.format(
            description=self.workflow_description or "Combined Workflow",
            total_cells=len(self.plan.cells),
            total_layers=total_layers,
            parallel_info="Parallel execution enabled ({} parallel layers).".format(
                parallel_layers
            )
            if parallel_layers > 0
            else "Sequential execution.",
            cell_list="\n".join(
                "  - Cell {}: {}".format(c.step_number, c.name) for c in self.plan.cells
            ),
        )

    def _generate_imports_section(self, all_imports: Set[str]) -> str:
        """Generate deduplicated imports section."""
        stdlib_imports = []
        typing_imports = []
        thirdparty_imports = []

        base_imports = {
            "import asyncio",
            "import json",
            "import os",
            "import re",
            "from typing import Dict, Any, List, Optional",
            "from datetime import datetime",
        }
        all_imports.update(base_imports)

        for imp in sorted(all_imports):
            if "typing" in imp:
                typing_imports.append(imp)
            elif any(pkg in imp for pkg in ["requests", "aiohttp", "anthropic"]):
                thirdparty_imports.append(imp)
            else:
                stdlib_imports.append(imp)

        sections = []
        sections.append("# Standard library imports")
        sections.extend(sorted(set(stdlib_imports)))

        if typing_imports:
            sections.append("")
            sections.append("# Type hints")
            sections.extend(sorted(set(typing_imports)))

        if thirdparty_imports:
            sections.append("")
            sections.append("# Third-party imports")
            sections.extend(sorted(set(thirdparty_imports)))

        return "\n".join(sections)

    def _generate_api_setup_section(self) -> str:
        """Generate the API configuration section."""
        return """# =============================================================================
# API CONFIGURATION
# =============================================================================

from paradigm_client import ParadigmClient

# Load credentials from environment
LIGHTON_API_KEY = os.environ.get("LIGHTON_API_KEY") or os.environ.get("PARADIGM_API_KEY")
LIGHTON_BASE_URL = os.environ.get("PARADIGM_BASE_URL", "https://paradigm.lighton.ai")
_ws_env = os.environ.get("PARADIGM_WORKSPACE_ID", "")
PARADIGM_WORKSPACE_ID = int(_ws_env) if _ws_env.strip() else None

if not LIGHTON_API_KEY:
    raise ValueError("LIGHTON_API_KEY or PARADIGM_API_KEY environment variable is required")"""

    def _generate_helper_functions(self) -> str:
        """Generate shared helper functions, including the per-cell trace shim."""
        return '''# =============================================================================
# HELPER FUNCTIONS
# =============================================================================

import contextvars as _contextvars
import io as _io
import sys as _sys
import time as _time

# Per-cell stdout buffer. Stored on a ContextVar — not a module global —
# so each task scheduled by ``asyncio.gather`` in a parallel layer carries
# its own buffer. With a module global, two parallel cells would race:
# whichever finished first would set the global to None, then the other
# would crash on ``_CURRENT_CELL_STDOUT.getvalue()`` at trace-record time.
_CURRENT_CELL_STDOUT: _contextvars.ContextVar = _contextvars.ContextVar(
    "_CURRENT_CELL_STDOUT", default=None
)


def print_output(message: str):
    """Print output message (also captured into the calling cell's buffer)."""
    line = "CELL_OUTPUT: {}".format(message)
    print(line)
    buf = _CURRENT_CELL_STDOUT.get()
    if buf is not None:
        buf.write(line + "\\n")


CELLS_TRACE: List[Dict[str, Any]] = []


async def _run_cell_with_trace(name: str, layer: int, layer_mode: str,
                               fn, context: Dict[str, Any]) -> Dict[str, Any]:
    """Run one cell, capturing timing + stdout + output-variable diff.

    Appends one entry to ``CELLS_TRACE``. Returns the dict the cell
    produced so the caller can ``context.update(...)`` it as before.

    Parallel-safe: we keep the per-cell buffer in a local ``buf`` and
    also publish it on a ContextVar that ``print_output`` reads. The
    local is what we record from, so trace fidelity is independent of
    other tasks mutating the ContextVar in their own contexts. We
    deliberately do NOT install ``contextlib.redirect_stdout``: it
    patches the process-global ``sys.stdout`` and would race across
    gathered tasks. Cells must call ``print_output(...)`` to be
    captured into the trace.
    """
    buf = _io.StringIO()
    _CURRENT_CELL_STDOUT.set(buf)
    snapshot_keys = set(context.keys())
    started = _time.perf_counter()
    status = "completed"
    error: Optional[str] = None
    try:
        result = await fn(context)
    except Exception as exc:  # noqa: BLE001 — surfaced into trace
        status = "failed"
        error = "{}: {}".format(type(exc).__name__, exc)
        result = {}
        elapsed = _time.perf_counter() - started
        CELLS_TRACE.append({
            "name": name,
            "layer": layer,
            "layer_mode": layer_mode,
            "execution_time_seconds": elapsed,
            "status": status,
            "input_variables": {k: str(v) for k, v in context.items()},
            "output_variables": {},
            "console_output": buf.getvalue(),
            "error": error,
        })
        _CURRENT_CELL_STDOUT.set(None)
        raise
    elapsed = _time.perf_counter() - started
    output_keys = set((result or {}).keys()) - snapshot_keys
    CELLS_TRACE.append({
        "name": name,
        "layer": layer,
        "layer_mode": layer_mode,
        "execution_time_seconds": elapsed,
        "status": status,
        "input_variables": {k: str(context[k]) for k in snapshot_keys if k in context},
        "output_variables": {k: str((result or {}).get(k)) for k in output_keys},
        "console_output": buf.getvalue(),
        "error": None,
    })
    _CURRENT_CELL_STDOUT.set(None)
    return result or {}'''

    def _generate_cell_function(
        self, cell: WorkflowCell, analysis: CellCodeAnalysis
    ) -> str:
        """Generate an async wrapper function for a cell."""
        func_name = self._cell_name_to_function(cell.name)
        inputs = cell.inputs_required or []
        params = ["context: Dict[str, Any]"]
        layer_mode = (
            "parallel"
            if len(self.cells_by_layer.get(cell.layer, [])) > 1
            else "sequential"
        )
        inputs_str = ", ".join(inputs) if inputs else "None"
        outputs_str = (
            ", ".join(cell.outputs_produced)
            if cell.outputs_produced
            else "context updates"
        )

        core_logic = self._process_core_logic(
            analysis.core_logic, inputs, cell.outputs_produced
        )

        function_code = '''
# -----------------------------------------------------------------------------
# CELL {step}: {name_upper}
# -----------------------------------------------------------------------------

async def {func_name}({params}) -> Dict[str, Any]:
    """
    Cell {step}: {name}

    {description}

    Layer: {layer} ({layer_mode})

    Inputs: {inputs_str}
    Outputs: {outputs_str}
    """

    # Cell logic (defines execute_cell)
{core_logic}

    # Execute the cell and return its result
    return await execute_cell(context)
'''.format(
            step=cell.step_number,
            name_upper=cell.name.upper(),
            name=cell.name,
            func_name=func_name,
            params=", ".join(params),
            description=cell.description,
            layer=cell.layer,
            layer_mode=layer_mode,
            inputs_str=inputs_str,
            outputs_str=outputs_str,
            core_logic=self._indent_code(core_logic, 4),
        )

        return function_code

    def _generate_main_execution(self) -> str:
        """Generate the main workflow execution function."""
        layers = sorted(self.cells_by_layer.keys())

        layer_code_blocks = []

        for layer_num in layers:
            cells = self.cells_by_layer[layer_num]

            if len(cells) == 1:
                cell = cells[0]
                func_name = self._cell_name_to_function(cell.name)
                block = "    # Layer {layer}: {name}\n".format(
                    layer=layer_num, name=cell.name
                )
                block += '    print_output("Executing Layer {layer}: {name}")\n'.format(
                    layer=layer_num, name=cell.name
                )
                block += (
                    "    layer_{layer}_result = await _run_cell_with_trace("
                    '"{name}", {layer}, "sequential", {func}, context)\n'
                ).format(layer=layer_num, name=cell.name, func=func_name)
                block += "    context.update(layer_{layer}_result)".format(
                    layer=layer_num
                )
                layer_code_blocks.append(block)
            else:
                cell_names = [c.name for c in cells]
                names_joined = ", ".join(cell_names)
                gather_args = []
                for c in cells:
                    gather_args.append(
                        '_run_cell_with_trace("{n}", {l}, "parallel", {f}, context.copy())'.format(
                            n=c.name,
                            l=layer_num,
                            f=self._cell_name_to_function(c.name),
                        )
                    )
                block = "    # Layer {layer}: PARALLEL ({names})\n".format(
                    layer=layer_num, names=names_joined
                )
                block += '    print_output("Executing Layer {layer} in parallel: {names}")\n'.format(
                    layer=layer_num, names=names_joined
                )
                block += "    layer_{layer}_results = await asyncio.gather(\n".format(
                    layer=layer_num
                )
                block += "        " + (",\n        ").join(gather_args) + "\n"
                block += "    )\n"
                block += "    for result in layer_{layer}_results:\n".format(
                    layer=layer_num
                )
                block += "        context.update(result)"
                layer_code_blocks.append(block)

        layers_joined = "\n\n".join(layer_code_blocks)

        plan_meta_literal = repr(
            {
                "cells": [
                    {
                        "name": c.name,
                        "description": c.description or "",
                        "layer": c.layer,
                        "layer_mode": "parallel"
                        if len(self.cells_by_layer.get(c.layer, [])) > 1
                        else "sequential",
                        "step_number": c.step_number,
                    }
                    for c in self.plan.cells
                ]
            }
        )

        return '''# =============================================================================
# MAIN WORKFLOW EXECUTION
# =============================================================================

PLAN_META: Dict[str, Any] = {plan_meta}


async def run_workflow(
    user_input: str,
    attached_file_ids: Optional[List[int]] = None
) -> Dict[str, Any]:
    """Execute the complete workflow."""
    context: Dict[str, Any] = {{
        "user_input": user_input,
        "attached_file_ids": attached_file_ids or []
    }}
    CELLS_TRACE.clear()

    print_output("Starting workflow with input: {{}}...".format(user_input[:100]))

{layers}

    print_output("Workflow completed successfully!")

    return {{
        "context": context,
        "cells_trace": list(CELLS_TRACE),
        "plan_meta": PLAN_META,
    }}'''.format(layers=layers_joined, plan_meta=plan_meta_literal)

    def _generate_entry_point(self) -> str:
        """Generate the standalone entry point."""
        return '''# =============================================================================
# ENTRY POINT
# =============================================================================

async def execute_workflow(user_input: str, file_ids: Optional[List[int]] = None) -> Dict[str, Any]:
    """
    Async entry point for workflow execution.

    Args:
        user_input: User's input query
        file_ids: Optional list of document file IDs

    Returns:
        Dict containing all workflow outputs
    """
    return await run_workflow(user_input, file_ids)


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print("Usage: python workflow.py <user_input> [file_id1,file_id2,...]")
        sys.exit(1)

    user_input = sys.argv[1]
    file_ids = None

    if len(sys.argv) > 2:
        file_ids = [int(fid) for fid in sys.argv[2].split(",")]

    result = asyncio.run(execute_workflow(user_input, file_ids))
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str))'''

    def _cell_name_to_function(self, name: str) -> str:
        """Convert a cell name to a valid Python function name."""
        name = re.sub(r"[^\w\s]", "", name)
        name = re.sub(r"\s+", "_", name)
        name = name.lower()
        if name and name[0].isdigit():
            name = "cell_" + name
        return "cell_{}".format(name) if name else "cell_unnamed"

    def _process_core_logic(
        self, code: str, inputs: List[str], outputs: List[str]
    ) -> str:
        """Ensure core logic contains an execute_cell definition, wrapping if needed."""
        if not code.strip():
            return "async def execute_cell(context):\n    return {}"

        # Verify execute_cell is defined in the core logic
        if "async def execute_cell" not in code:
            # Wrap the raw code in an execute_cell function as fallback
            logger.warning(
                "Core logic missing execute_cell definition, wrapping automatically"
            )
            indented = self._indent_code(code, 4)
            return (
                "async def execute_cell(context):\n{indented}\n    return {{}}".format(
                    indented=indented
                )
            )

        return code

    def _indent_code(self, code: str, spaces: int) -> str:
        """Indent each non-empty line by the given number of spaces."""
        indent = " " * spaces
        lines = code.split("\n")
        return "\n".join(indent + line if line.strip() else line for line in lines)


def _validate_combined_code_compiles(code: str) -> None:
    """Raise ``ValueError`` when ``code`` does not parse as Python.

    Centralises the syntax check so every consumer of the combiner (web
    register, web download ZIP, MCP package ZIP) gets the same guarantee:
    we never hand non-compiling source to a downstream that will only blow
    up later. Originally added after a cell docstring beginning with
    "from the subsection ..." was lifted into the imports section and
    produced an invalid combined module; the fix to ``_analyze_cell_code``
    covers that case, and this guard is the safety net for the next one.
    """
    try:
        compile(code, "<combined-workflow>", "exec")
    except SyntaxError as e:
        lines = code.split("\n")
        lineno = e.lineno or 1
        lo = max(0, lineno - 4)
        hi = min(len(lines), lineno + 3)
        context = "\n".join(
            "{marker}{n:4d}: {line}".format(
                marker=" >>> " if (i + 1) == lineno else "     ",
                n=i + 1,
                line=lines[i],
            )
            for i in range(lo, hi)
        )
        raise ValueError(
            "Combined workflow code did not parse (line {}: {}):\n{}".format(
                lineno, e.msg, context
            )
        ) from e


def combine_workflow_cells(plan: WorkflowPlan, workflow_description: str = "") -> str:
    """Combine workflow cells into a single executable script."""
    combiner = WorkflowCombiner(plan, workflow_description)
    code = combiner.combine()
    _validate_combined_code_compiles(code)
    return code
