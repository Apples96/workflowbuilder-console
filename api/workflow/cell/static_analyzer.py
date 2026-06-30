"""Static AST analysis that reconciles LLM-declared cell metadata against actual code.

The planner LLM declares each cell's ``inputs_required``, ``outputs_produced``, and
``paradigm_tools_used`` as part of its ``tool_use`` response. Those declarations
can drift from what the cell generator's emitted code actually does — the LLM may
forget to update the metadata after revising code, hallucinate a method name, or
use a slightly different output key than it claimed.

This module statically analyses a generated cell's Python source via the standard
``ast`` module and reconciles the metadata against reality. The result is metadata
that faithfully describes what the cell *does*, not what the planner *said* it
would do — critical for any external optimizer or evaluator that consumes the
metadata as a correctness gate.

The reconciliation is best-effort: if AST analysis fails (for example because the
code uses dynamic ``context`` access or computed return values), the cell's
declared metadata is preserved untouched and a debug message is logged.
"""

import ast
import logging
from typing import Optional, Set

from ..models import WorkflowCell

logger = logging.getLogger(__name__)


# Methods exposed by the standalone Paradigm client. When attribute access on any
# variable matches one of these names, we count it as a Paradigm tool call. Keep
# this list aligned with ``paradigm_client_standalone.py``.
_PARADIGM_METHODS: Set[str] = {
    "agent_query",
    "doc_search",
    "chat_completion",
    "get_file",
    "get_file_chunks",
    "list_documents",
    "upload_file",
    "delete_file",
    "wait_for_embedding",
}


class CellAnalysis:
    """AST-extracted facts about a single cell."""

    def __init__(self) -> None:
        self.inputs_used: Set[str] = set()
        self.outputs_returned: Set[str] = set()
        self.paradigm_methods_called: Set[str] = set()
        # True when we encountered a non-static read/return that we couldn't resolve.
        self.has_dynamic_input_access: bool = False
        self.has_dynamic_return: bool = False


def analyze_cell_code(code: str) -> Optional[CellAnalysis]:
    """Run the AST walk on a cell's generated code.

    Returns ``None`` if the code can't be parsed (syntactically broken). Otherwise,
    returns a :class:`CellAnalysis` with whatever could be extracted.
    """
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        logger.warning("static_analyzer: cannot parse cell code (%s)", exc)
        return None

    analysis = CellAnalysis()
    _walk(tree, analysis)
    return analysis


def _walk(tree: ast.AST, a: CellAnalysis) -> None:
    """Single AST walk that populates the inputs / outputs / paradigm-call sets."""
    # Track ``name = {...}`` so we can resolve ``return name`` to a key set.
    dict_assignments: dict = {}

    for node in ast.walk(tree):
        # context["x"] — input reads with a string-literal key.
        if isinstance(node, ast.Subscript) and _is_context_name(node.value):
            key = _const_str(node.slice)
            if isinstance(key, str):
                a.inputs_used.add(key)
            else:
                a.has_dynamic_input_access = True

        if isinstance(node, ast.Call):
            # context.get("x", ...) — input reads with a string-literal key.
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "get"
                and _is_context_name(node.func.value)
                and node.args
            ):
                key = _const_str(node.args[0])
                if isinstance(key, str):
                    a.inputs_used.add(key)
                else:
                    a.has_dynamic_input_access = True

            # <anything>.<paradigm_method>(...) — Paradigm API tool calls. We
            # don't track the receiver name to avoid false negatives when the
            # generated code names the client something other than ``client``.
            if isinstance(node.func, ast.Attribute) and node.func.attr in _PARADIGM_METHODS:
                a.paradigm_methods_called.add(node.func.attr)

        # ``name = {...}`` — remember key set for later ``return name`` resolution.
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict):
            keys = _dict_literal_keys(node.value)
            if keys is not None:
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        dict_assignments[tgt.id] = keys

        # ``return {...}`` or ``return name``.
        if isinstance(node, ast.Return) and node.value is not None:
            if isinstance(node.value, ast.Dict):
                keys = _dict_literal_keys(node.value)
                if keys is None:
                    a.has_dynamic_return = True
                else:
                    a.outputs_returned.update(keys)
            elif isinstance(node.value, ast.Name) and node.value.id in dict_assignments:
                a.outputs_returned.update(dict_assignments[node.value.id])
            else:
                a.has_dynamic_return = True


def _is_context_name(node: ast.AST) -> bool:
    """True when the node is ``Name(id='context')``."""
    return isinstance(node, ast.Name) and node.id == "context"


def _const_str(node: ast.AST) -> Optional[str]:
    """Return the string value of an ``ast.Constant`` (or 3.8-era ``ast.Index``)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    # Python 3.8 wraps subscript slices in ast.Index; on 3.9+ the node is direct.
    if hasattr(ast, "Index") and isinstance(node, ast.Index):  # type: ignore[attr-defined]
        return _const_str(node.value)  # type: ignore[attr-defined]
    return None


def _dict_literal_keys(node: ast.Dict) -> Optional[Set[str]]:
    """Extract string keys from a dict literal. Returns None for any non-static key."""
    keys: Set[str] = set()
    for k in node.keys:
        if k is None:
            # ``{**other}`` unpacking — we can't statically resolve.
            return None
        s = _const_str(k)
        if s is None:
            return None
        keys.add(s)
    return keys


def reconcile_cell_metadata(cell: WorkflowCell, code: str) -> bool:
    """Mutate ``cell`` so its metadata reflects what ``code`` actually does.

    Returns ``True`` when reconciliation ran (regardless of whether anything
    changed); ``False`` when the code couldn't be analysed at all.

    Policy:
      * ``paradigm_tools_used``: replaced with the statically-detected method
        calls (matched against the known Paradigm method-name set).
      * ``inputs_required``: replaced with the statically-detected reads, *unless*
        the cell uses dynamic context access (in which case the declared list is
        preserved as the best available description).
      * ``outputs_produced``: replaced with the statically-detected returned dict
        keys, *unless* a return path is non-static (preserving declarations).
        Empty AST results never overwrite a non-empty declaration — that path
        usually means the analyser missed something rather than the cell really
        producing nothing.
    """
    analysis = analyze_cell_code(code)
    if analysis is None:
        return False

    cell_label = cell.name or cell.id

    # paradigm_tools_used — always trust the AST result.
    declared_tools = set(cell.paradigm_tools_used or [])
    if analysis.paradigm_methods_called != declared_tools:
        logger.info(
            "static_analyzer: cell '%s' paradigm_tools_used reconciled "
            "(added=%s removed=%s)",
            cell_label,
            sorted(analysis.paradigm_methods_called - declared_tools),
            sorted(declared_tools - analysis.paradigm_methods_called),
        )
    cell.paradigm_tools_used = sorted(analysis.paradigm_methods_called)

    # inputs_required — replace only when reads were fully resolvable.
    if not analysis.has_dynamic_input_access:
        declared_inputs = set(cell.inputs_required or [])
        if analysis.inputs_used != declared_inputs:
            logger.info(
                "static_analyzer: cell '%s' inputs_required reconciled "
                "(added=%s removed=%s)",
                cell_label,
                sorted(analysis.inputs_used - declared_inputs),
                sorted(declared_inputs - analysis.inputs_used),
            )
        cell.inputs_required = sorted(analysis.inputs_used)
    else:
        logger.debug(
            "static_analyzer: cell '%s' has dynamic context access; preserving declared inputs",
            cell_label,
        )

    # outputs_produced — replace only when returns were fully resolvable AND
    # the analyzer found at least one key (an empty result on a non-trivial cell
    # almost always means the analyzer missed a less-common return shape).
    if not analysis.has_dynamic_return and analysis.outputs_returned:
        declared_outputs = set(cell.outputs_produced or [])
        if analysis.outputs_returned != declared_outputs:
            logger.warning(
                "static_analyzer: cell '%s' outputs_produced drift "
                "(declared=%s actual=%s); replacing with actual",
                cell_label,
                sorted(declared_outputs),
                sorted(analysis.outputs_returned),
            )
        cell.outputs_produced = sorted(analysis.outputs_returned)
    else:
        logger.debug(
            "static_analyzer: cell '%s' has dynamic/empty return path; preserving declared outputs",
            cell_label,
        )

    return True
