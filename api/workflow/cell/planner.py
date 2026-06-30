"""Cell-based workflow planner: breaks user descriptions into executable cell plans."""

import json
import logging
import re
from typing import Optional, Dict, Any, Tuple, List

from ..models import WorkflowPlan, WorkflowCell, CellStatus
from ...clients import create_anthropic_client
from ...config import settings
from ..prompts.loader import PromptLoader

logger = logging.getLogger(__name__)


# Tool schema for structured plan output via Anthropic tool_use.
# Forcing the LLM through this tool guarantees every cell ships with
# success_criteria, inputs_required, outputs_produced, etc. — the fields
# the downstream evaluator and any external optimizer use as correctness gates.
PLANNING_TOOL = {
    "name": "submit_workflow_plan",
    "description": (
        "Submit a structured workflow plan composed of cells (one per step) and a shared "
        "context schema describing every variable that flows between cells. Every cell "
        "MUST include cell-specific success_criteria — these drive the LLM evaluator and "
        "any downstream optimizer; cells without precise criteria cannot be validated."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "title": {
                "type": "string",
                "minLength": 3,
                "maxLength": 80,
                "description": (
                    "A clear, human-readable title for the whole workflow (3-7 words, Title Case, "
                    "no trailing punctuation). It must describe what the workflow DOES, not who runs "
                    "it or which tools it uses. Good: 'UGAP DC4 Compliance Check', 'Investment "
                    "Email Summarizer'. Bad: 'Workflow', 'My Workflow', 'Document Workflow', "
                    "'Run Cells'. This title is what the user sees in their saved-workflows list "
                    "and on the final report."
                ),
            },
            "cells": {
                "type": "array",
                "minItems": 1,
                "description": "Ordered list of workflow cells. Each cell is one discrete executable step.",
                "items": {
                    "type": "object",
                    "properties": {
                        "step_number": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "1-indexed sequential step number across the whole workflow.",
                        },
                        "layer": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "Execution layer (1, 2, 3...). Cells with the same layer run in parallel.",
                        },
                        "sublayer_index": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "Position within the layer, 1-indexed. Used for X.Y display.",
                        },
                        "name": {
                            "type": "string",
                            "minLength": 1,
                            "description": "Short descriptive name (2-4 words).",
                        },
                        "description": {
                            "type": "string",
                            "minLength": 1,
                            "description": "Detailed description of what the cell does, ideally a numbered recipe.",
                        },
                        "depends_on": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": (
                                "Step IDs (as strings like '1.1', '2.1') whose outputs this cell consumes. "
                                "Empty array if the cell has no upstream data dependencies."
                            ),
                        },
                        "inputs_required": {
                            "type": "array",
                            "items": {"type": "string", "minLength": 1},
                            "description": (
                                "Variable names this cell reads from execution_context. "
                                "Use [] only if the cell genuinely needs no inputs."
                            ),
                        },
                        "outputs_produced": {
                            "type": "array",
                            "items": {"type": "string", "minLength": 1},
                            "minItems": 1,
                            "description": (
                                "Variable names this cell adds to execution_context. "
                                "Every cell MUST produce at least one output (final cell typically produces 'final_result')."
                            ),
                        },
                        "paradigm_tools_used": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": (
                                "Names of Paradigm API tools this cell calls (agent_query, doc_search, "
                                "get_file_chunks, etc.). Empty array if the cell is pure Python."
                            ),
                        },
                        "success_criteria": {
                            "type": "string",
                            "minLength": 30,
                            "description": (
                                "Bullet-pointed validation criteria (use \\n between bullets). "
                                "Mix hard structural checks (must return dict with key X) and soft quality "
                                "criteria (answer should address user_input). Be specific — vague criteria "
                                "like 'output should be good' are not acceptable."
                            ),
                        },
                    },
                    "required": [
                        "step_number",
                        "layer",
                        "sublayer_index",
                        "name",
                        "description",
                        "depends_on",
                        "inputs_required",
                        "outputs_produced",
                        "paradigm_tools_used",
                        "success_criteria",
                    ],
                },
            },
            "shared_context_schema": {
                "type": "object",
                "additionalProperties": {"type": "string"},
                "description": (
                    "Mapping of variable name to a short type/description string. Must include every "
                    "variable any cell reads or writes (e.g. 'document_mapping': 'Dict[str, int] mapping "
                    "document type to file_id')."
                ),
            },
        },
        "required": ["title", "cells", "shared_context_schema"],
    },
}


# Minimum-length sanity floors enforced *after* tool_use returns. The schema's
# `minLength` is a hint to the model; we still validate the actual content.
_MIN_SUCCESS_CRITERIA_LEN = 30
_MIN_DESCRIPTION_LEN = 10
_MIN_TITLE_LEN = 3
_MAX_TITLE_LEN = 80
_PLAN_RETRY_LIMIT = 1


def parse_layer_structure_from_description(
    description: str,
) -> Dict[str, Tuple[int, int]]:
    """Extract STEP X.Y patterns from description into (layer, sublayer_index) tuples."""
    layer_structure = {}

    # Matches "STEP X.Y:" / "STEP X.Y -" variants
    step_pattern = re.compile(r"STEP\s+(\d+)\.(\d+)\s*[:\-]", re.IGNORECASE)

    for match in step_pattern.finditer(description):
        layer = int(match.group(1))
        sublayer = int(match.group(2))
        step_id = "{}.{}".format(layer, sublayer)
        layer_structure[step_id] = (layer, sublayer)
        logger.debug(
            "Parsed step {} -> layer={}, sublayer={}".format(step_id, layer, sublayer)
        )

    if layer_structure:
        layers = {}
        for step_id, (layer, sublayer) in layer_structure.items():
            if layer not in layers:
                layers[layer] = []
            layers[layer].append(step_id)

        parallel_layers = [layer for layer, steps in layers.items() if len(steps) > 1]
        if parallel_layers:
            logger.info(
                "Detected parallel structure: {} total layers, parallel layers: {}".format(
                    len(layers), parallel_layers
                )
            )
        else:
            logger.info(
                "Detected sequential structure: {} layers, no parallelization".format(
                    len(layers)
                )
            )

    return layer_structure


def load_planner_prompt() -> str:
    """Load the workflow planner system prompt from markdown file."""
    return PromptLoader.load("planner")


class WorkflowPlanner:
    """Creates workflow plans from natural language descriptions using Claude."""

    def __init__(self, anthropic_client=None):
        self.anthropic_client = anthropic_client or create_anthropic_client()

    async def create_plan(
        self,
        description: str,
        context: Optional[Dict[str, Any]] = None,
        output_example: Optional[str] = None,
        available_tools=None,
    ) -> WorkflowPlan:
        """Create a workflow plan from a natural language description.

        Args:
            description: Natural language workflow description
            context: Additional context (file IDs, etc.)
            output_example: Example of desired output format
            available_tools: AgentDiscoveryResponse with discovered tools (optional)
        """
        logger.info("Creating workflow plan for: {}...".format(description[:100]))

        system_prompt = load_planner_prompt()
        if not system_prompt:
            raise Exception("Could not load planner system prompt")

        # Inject discovered tools into the system prompt if available
        if available_tools:
            system_prompt = self._inject_tools_into_prompt(
                system_prompt, available_tools
            )

        user_message = self._build_user_message(description, context, output_example)

        try:
            # Parse expected layer structure before calling Claude so we can fix mismatches
            expected_layer_structure = parse_layer_structure_from_description(
                description
            )

            if expected_layer_structure:
                logger.info(
                    "Parsed expected layer structure with {} steps from description".format(
                        len(expected_layer_structure)
                    )
                )
            else:
                logger.info(
                    "No STEP X.Y pattern found in description, using Claude's layer assignments"
                )

            plan_data, repair_feedback = await self._call_planner(
                system_prompt=system_prompt,
                user_message=user_message,
            )

            # Retry once with structured feedback if the first response was
            # malformed (missing tool_use block or fields failing post-receipt
            # validation). With tool_use+tool_choice this is a rare safety net
            # rather than the common path. We re-issue a fresh single-turn
            # request so we don't have to manage tool_result blocks from the
            # rejected attempt.
            attempt = 0
            while repair_feedback and attempt < _PLAN_RETRY_LIMIT:
                attempt += 1
                logger.warning(
                    "Planner output failed validation, retrying ({}/{}): {}".format(
                        attempt, _PLAN_RETRY_LIMIT, repair_feedback
                    )
                )
                retry_message = (
                    "{original}\n\n"
                    "RETRY NOTE: Your previous submission was rejected for these reasons: {feedback}\n"
                    "Submit the plan again via the submit_workflow_plan tool, fixing every flagged cell. "
                    "Every cell MUST have non-empty success_criteria and outputs_produced."
                ).format(original=user_message, feedback=repair_feedback)
                plan_data, repair_feedback = await self._call_planner(
                    system_prompt=system_prompt,
                    user_message=retry_message,
                )

            if repair_feedback:
                raise Exception(
                    "Planner failed to produce a valid plan after {} retries: {}".format(
                        _PLAN_RETRY_LIMIT, repair_feedback
                    )
                )

            plan = self._create_plan_from_data(
                plan_data, description, expected_layer_structure, output_example
            )

            if plan.is_parallel_workflow():
                layers = plan.get_cells_by_layer()
                parallel_layers = [
                    layer for layer, cells in layers.items() if len(cells) > 1
                ]
                logger.info(
                    "Created PARALLEL plan with {} cells across {} layers (parallel: {})".format(
                        len(plan.cells), len(layers), parallel_layers
                    )
                )
            else:
                logger.info(
                    "Created SEQUENTIAL plan with {} cells".format(len(plan.cells))
                )

            return plan

        except Exception as e:
            logger.error("Planning failed: {}".format(str(e)))
            raise Exception("Failed to create workflow plan: {}".format(str(e)))

    async def _call_planner(
        self,
        system_prompt: str,
        user_message: str,
    ) -> Tuple[Dict[str, Any], Optional[str]]:
        """Call Claude with the planning tool and return (plan_data, repair_feedback).

        repair_feedback is None on a clean response. When non-None, it is a short
        human-readable description of what's wrong with the response — passed back
        to the model on retry.
        """
        response = self.anthropic_client.messages.create(
            model=settings.anthropic_model,
            max_tokens=settings.anthropic_max_tokens_plan,
            system=[
                {
                    "type": "text",
                    "text": system_prompt,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            messages=[{"role": "user", "content": user_message}],
            tools=[PLANNING_TOOL],
            tool_choice={"type": "tool", "name": "submit_workflow_plan"},
        )

        if response.stop_reason == "max_tokens":
            logger.warning(
                "Planner response was TRUNCATED (hit max_tokens={}). "
                "Tool input may be incomplete.".format(
                    settings.anthropic_max_tokens_plan
                )
            )

        plan_data = self._extract_tool_input(response)
        if plan_data is None:
            # Defensive: tool_choice should force a tool_use block, but if Anthropic
            # returns plain text (e.g. on certain refusals), salvage via the legacy
            # JSON parser so we don't lose the whole call.
            text_content = ""
            for block in response.content:
                if hasattr(block, "text"):
                    text_content += block.text
            if text_content:
                logger.warning(
                    "Planner returned no tool_use block — falling back to JSON parsing "
                    "({} chars of text).".format(len(text_content))
                )
                try:
                    plan_data = self._parse_plan_output(text_content)
                except Exception as e:
                    return (
                        {},
                        "model returned no submit_workflow_plan tool call: {}".format(
                            e
                        ),
                    )
            else:
                return (
                    {},
                    "model returned no submit_workflow_plan tool call and no text",
                )

        repair_feedback = self._validate_tool_input(plan_data)
        return plan_data, repair_feedback

    def _extract_tool_input(self, response) -> Optional[Dict[str, Any]]:
        """Pull the submit_workflow_plan tool_use input from a Claude response."""
        try:
            for block in response.content:
                if (
                    getattr(block, "type", None) == "tool_use"
                    and getattr(block, "name", "") == "submit_workflow_plan"
                ):
                    return block.input
        except Exception as e:
            logger.warning("Failed to extract tool_use block: {}".format(e))
        return None

    def _validate_tool_input(self, plan_data: Dict[str, Any]) -> Optional[str]:
        """Check required-field presence and minimum quality on the tool input.

        Returns a short repair-feedback string if invalid (so the model can fix
        the specific issue on retry), or None if the plan looks usable.
        """
        if not isinstance(plan_data, dict):
            return "tool input was not a JSON object"

        cells = plan_data.get("cells")
        if not isinstance(cells, list) or not cells:
            return (
                "cells field is missing or empty — every plan needs at least one cell"
            )

        # Surface ALL violations in a single feedback message so the model can
        # fix them in one retry instead of N round trips.
        violations: List[str] = []
        title = plan_data.get("title")
        if not isinstance(title, str) or not title.strip():
            violations.append(
                "title is missing or empty — provide a clear 3-7 word workflow title"
            )
        else:
            stripped_title = title.strip()
            if len(stripped_title) < _MIN_TITLE_LEN:
                violations.append(
                    "title is too short (got {} chars, need >={})".format(
                        len(stripped_title), _MIN_TITLE_LEN
                    )
                )
            elif len(stripped_title) > _MAX_TITLE_LEN:
                violations.append(
                    "title is too long (got {} chars, max {})".format(
                        len(stripped_title), _MAX_TITLE_LEN
                    )
                )
        for idx, cell in enumerate(cells, 1):
            if not isinstance(cell, dict):
                violations.append("cell {} is not an object".format(idx))
                continue
            cell_label = cell.get("name") or "cell #{}".format(idx)
            sc = cell.get("success_criteria")
            if not isinstance(sc, str) or len(sc.strip()) < _MIN_SUCCESS_CRITERIA_LEN:
                violations.append(
                    "cell '{}' has missing or too-short success_criteria (need >={} chars of specific bullet points)".format(
                        cell_label, _MIN_SUCCESS_CRITERIA_LEN
                    )
                )
            outputs = cell.get("outputs_produced")
            if not isinstance(outputs, list) or not outputs:
                violations.append(
                    "cell '{}' has empty outputs_produced — every cell must produce at least one variable".format(
                        cell_label
                    )
                )
            desc = cell.get("description")
            if not isinstance(desc, str) or len(desc.strip()) < _MIN_DESCRIPTION_LEN:
                violations.append(
                    "cell '{}' has missing or too-short description".format(cell_label)
                )
            if not isinstance(cell.get("name"), str) or not cell["name"].strip():
                violations.append("cell #{} has missing or empty name".format(idx))

        if "shared_context_schema" not in plan_data or not isinstance(
            plan_data["shared_context_schema"], dict
        ):
            violations.append("shared_context_schema is missing or not an object")

        if violations:
            # Cap feedback length so retries don't balloon the prompt.
            joined = "; ".join(violations[:8])
            if len(violations) > 8:
                joined += "; ... and {} more".format(len(violations) - 8)
            return joined
        return None

    def _build_user_message(
        self,
        description: str,
        context: Optional[Dict[str, Any]] = None,
        output_example: Optional[str] = None,
    ) -> str:
        """Build the user message for the planning request."""
        message_parts = [
            "Create a workflow plan for the following description:",
            "",
            "WORKFLOW DESCRIPTION:",
            description,
            "",
        ]

        if context:
            message_parts.append("ADDITIONAL CONTEXT:")
            if context.get("uploaded_file_ids"):
                message_parts.append(
                    "- User has attached files with IDs: {}".format(
                        context["uploaded_file_ids"]
                    )
                )
                message_parts.append(
                    "- These are available as 'attached_file_ids' in the first cell"
                )
            if context.get("use_uploaded_files"):
                message_parts.append("- The workflow should use the attached files")
            message_parts.append("")

        if output_example:
            message_parts.append(
                "OUTPUT EXAMPLE (for deriving final cell success criteria):"
            )
            message_parts.append("")
            message_parts.append(
                "The user has provided this example of their desired output format:"
            )
            message_parts.append("```")
            message_parts.append(output_example)
            message_parts.append("```")
            message_parts.append("")
            message_parts.append(
                "IMPORTANT: Use this example to derive success_criteria for the FINAL CELL ONLY."
            )
            message_parts.append(
                "- Identify the format type (table, list, JSON, prose, etc.)"
            )
            message_parts.append(
                "- Identify structural elements (columns, sections, required fields)"
            )
            message_parts.append(
                "- Create verifiable criteria based on structure, NOT content"
            )
            message_parts.append(
                "- Intermediate cells should use standard criteria based on their descriptions"
            )
            message_parts.append("")

        message_parts.append(
            "Generate a JSON plan with discrete cells for this workflow."
        )

        return "\n".join(message_parts)

    def _inject_tools_into_prompt(self, system_prompt: str, available_tools) -> str:
        """Replace the hardcoded PARADIGM TOOL NAMES section with discovered tools.

        Args:
            system_prompt: The loaded planner.md content
            available_tools: AgentDiscoveryResponse with native_tools and mcp_tools

        Returns:
            Updated system prompt with dynamic tool list
        """
        # Build the replacement section
        lines = ["## PARADIGM TOOL NAMES (for paradigm_tools_used field)", ""]
        lines.append(
            "Use these tool names in the `paradigm_tools_used` array. "
            "The cell code generator has full API documentation — you just need to "
            "specify WHICH tools each cell uses."
        )
        lines.append("")

        # Native tools
        native_tools = getattr(available_tools, "native_tools", [])
        if native_tools:
            lines.append("### Native Tools")
            for tool in native_tools:
                name = (
                    getattr(tool, "name", "")
                    if hasattr(tool, "name")
                    else tool.get("name", "")
                )
                desc = (
                    getattr(tool, "description", "")
                    if hasattr(tool, "description")
                    else tool.get("description", "")
                )
                lines.append("- `{}` — {}".format(name, desc or name))
            lines.append("")

        # MCP tools
        mcp_tools = getattr(available_tools, "mcp_tools", [])
        if mcp_tools:
            lines.append("### MCP Tools (called via agent_query)")
            for tool in mcp_tools:
                name = (
                    getattr(tool, "name", "")
                    if hasattr(tool, "name")
                    else tool.get("name", "")
                )
                desc = (
                    getattr(tool, "description", "")
                    if hasattr(tool, "description")
                    else tool.get("description", "")
                )
                lines.append("- `{}` — {}".format(name, desc or name))
            lines.append("")
            lines.append(
                "Note: MCP tools are invoked through agent_query. "
                "The agent routes to the correct MCP tool automatically based on the query."
            )
            lines.append("")

        replacement = "\n".join(lines)

        # Find and replace the existing section
        # Match from "## PARADIGM TOOL NAMES" to the next "##" heading or end of relevant content
        import re

        pattern = r"## PARADIGM TOOL NAMES.*?(?=\n## [A-Z]|\n---|\Z)"
        if re.search(pattern, system_prompt, re.DOTALL):
            result = re.sub(
                pattern, replacement.rstrip(), system_prompt, count=1, flags=re.DOTALL
            )
            logger.info(
                "Injected {} native tools and {} MCP tools into planner prompt".format(
                    len(native_tools), len(mcp_tools)
                )
            )
            return result
        else:
            # Section not found — append at end
            logger.warning(
                "Could not find PARADIGM TOOL NAMES section, appending tools"
            )
            return system_prompt + "\n\n" + replacement

    def _parse_plan_output(self, raw_output: str) -> Dict[str, Any]:
        """Parse the JSON plan from Claude's raw output, handling markdown and truncation."""
        cleaned = raw_output.strip()

        # Remove markdown code blocks if present
        if "```json" in cleaned:
            cleaned = cleaned.split("```json")[1].split("```")[0]
        elif "```" in cleaned:
            cleaned = cleaned.split("```")[1].split("```")[0]

        cleaned = cleaned.strip()

        try:
            return json.loads(cleaned)
        except json.JSONDecodeError as e:
            error_line = e.lineno if hasattr(e, "lineno") else None
            error_col = e.colno if hasattr(e, "colno") else None
            error_pos = e.pos if hasattr(e, "pos") else None

            logger.error("Failed to parse plan JSON: {}".format(e))
            logger.error(
                "Error at line {}, column {}, position {}".format(
                    error_line, error_col, error_pos
                )
            )

            if error_pos:
                start = max(0, error_pos - 200)
                end = min(len(cleaned), error_pos + 200)
                context = cleaned[start:end]
                logger.error("Context around error: ...{}...".format(context))

            try:
                import tempfile

                with tempfile.NamedTemporaryFile(
                    mode="w", suffix=".json", delete=False
                ) as f:
                    f.write(raw_output)
                    logger.error("Full output saved to: {}".format(f.name))
            except Exception:
                logger.error(
                    "Full raw output (first 2000 chars): {}".format(raw_output[:2000])
                )

            fixed_json = self._try_fix_json(cleaned)
            if fixed_json:
                try:
                    result = json.loads(fixed_json)
                    logger.info("Successfully parsed JSON after auto-fix")
                    return result
                except json.JSONDecodeError:
                    logger.error("Auto-fix failed")

            # Fallback: extract outermost JSON object with regex
            json_match = re.search(r"\{[\s\S]*\}", raw_output)
            if json_match:
                try:
                    return json.loads(json_match.group())
                except json.JSONDecodeError:
                    pass

            raise Exception("Failed to parse workflow plan: {}".format(str(e)))

    def _try_fix_json(self, json_str: str) -> Optional[str]:
        """Attempt to fix trailing commas and truncated structures in malformed JSON."""
        try:
            fixed = re.sub(r",(\s*[}\]])", r"\1", json_str)
            fixed = self._close_truncated_json(fixed)

            return fixed
        except Exception as e:
            logger.error("JSON auto-fix error: {}".format(e))
            return None

    def _close_truncated_json(self, json_str: str) -> str:
        """Close truncated JSON by tracking open structures and appending missing closers."""
        stack = []
        in_string = False
        escape_next = False
        i = 0

        while i < len(json_str):
            char = json_str[i]

            if escape_next:
                escape_next = False
                i += 1
                continue

            if char == "\\" and in_string:
                escape_next = True
                i += 1
                continue

            if char == '"':
                in_string = not in_string
                i += 1
                continue

            if not in_string:
                if char == "{":
                    stack.append("}")
                elif char == "[":
                    stack.append("]")
                elif char in ("}", "]"):
                    if stack and stack[-1] == char:
                        stack.pop()

            i += 1

        if in_string:
            last_quote = json_str.rfind('"')
            if last_quote > 0:
                before_quote = json_str[:last_quote].rstrip()
                if before_quote.endswith(":"):
                    json_str = json_str[:last_quote] + '""'
                else:
                    json_str = json_str + '"'

        json_str = json_str.rstrip()
        if json_str.endswith(","):
            json_str = json_str[:-1]

        if stack:
            logger.info("Closing {} unclosed JSON structures".format(len(stack)))
            json_str = json_str.rstrip().rstrip(",")
            json_str += "".join(reversed(stack))

        return json_str

    def _create_plan_from_data(
        self,
        plan_data: Dict[str, Any],
        description: str,
        expected_layer_structure: Optional[Dict[str, Tuple[int, int]]] = None,
        output_example: Optional[str] = None,
    ) -> WorkflowPlan:
        """Create a WorkflowPlan from parsed JSON data and apply layer structure fixes."""
        title_value = plan_data.get("title")
        plan = WorkflowPlan(
            description=description,
            title=title_value.strip() if isinstance(title_value, str) else None,
            shared_context_schema=plan_data.get("shared_context_schema", {}),
            output_example=output_example,
            status="ready",
        )

        cells_data = plan_data.get("cells", [])
        for cell_data in cells_data:
            cell = WorkflowCell(
                workflow_id=plan.workflow_id,
                step_number=cell_data.get("step_number", 0),
                name=cell_data.get("name", "Unnamed Step"),
                description=cell_data.get("description", ""),
                layer=cell_data.get("layer", 1),
                sublayer_index=cell_data.get("sublayer_index", 1),
                depends_on=cell_data.get("depends_on", []),
                inputs_required=cell_data.get("inputs_required", []),
                outputs_produced=cell_data.get("outputs_produced", []),
                paradigm_tools_used=cell_data.get("paradigm_tools_used", []),
                success_criteria=cell_data.get("success_criteria"),
                status=CellStatus.PENDING,
            )
            plan.cells.append(cell)

        if expected_layer_structure:
            self._fix_layer_structure(plan, expected_layer_structure)

        self._validate_plan(plan)

        return plan

    def _fix_layer_structure(
        self, plan: WorkflowPlan, expected_structure: Dict[str, Tuple[int, int]]
    ) -> None:
        """Fix cell layer assignments to match the STEP X.Y structure from the description."""
        if not expected_structure:
            logger.info("No expected structure provided, skipping layer fix")
            return

        # Cells are assumed to be in the same order as they appear in the description
        sorted_steps = sorted(
            expected_structure.keys(),
            key=lambda s: (
                int(s.split(".")[0]),  # Primary sort by layer
                int(s.split(".")[1]),  # Secondary sort by sublayer
            ),
        )

        if len(plan.cells) != len(sorted_steps):
            logger.warning(
                "Cell count ({}) doesn't match expected step count ({}), attempting best-effort fix".format(
                    len(plan.cells), len(sorted_steps)
                )
            )

        fixes_made = 0

        for i, cell in enumerate(plan.cells):
            if i < len(sorted_steps):
                step_id = sorted_steps[i]
                expected_layer, expected_sublayer = expected_structure[step_id]

                if (
                    cell.layer != expected_layer
                    or cell.sublayer_index != expected_sublayer
                ):
                    logger.info(
                        "Fixing cell '{}': layer {} -> {}, sublayer {} -> {}".format(
                            cell.name,
                            cell.layer,
                            expected_layer,
                            cell.sublayer_index,
                            expected_sublayer,
                        )
                    )
                    cell.layer = expected_layer
                    cell.sublayer_index = expected_sublayer
                    fixes_made += 1

        if fixes_made > 0:
            logger.info("Fixed layer structure for {} cells".format(fixes_made))

            layers = plan.get_cells_by_layer()
            parallel_layers = [
                layer for layer, cells in layers.items() if len(cells) > 1
            ]
            if parallel_layers:
                logger.info(
                    "Corrected plan has {} layers with parallelization in: {}".format(
                        len(layers), parallel_layers
                    )
                )
        else:
            logger.info("Layer structure was already correct, no fixes needed")

    def _validate_plan(self, plan: WorkflowPlan) -> None:
        """Validate plan coherence: cell existence, final_result output, dependencies, and layer structure."""
        if not plan.cells:
            raise Exception("Plan must have at least one cell")

        # Belt-and-suspenders: even with tool_use forcing the schema, fail loud
        # if a cell slipped through without success_criteria or outputs_produced.
        # An optimizer or evaluator silently degrading on these would mask bugs.
        critical_violations: List[str] = []
        for cell in plan.cells:
            if not cell.success_criteria or not cell.success_criteria.strip():
                critical_violations.append(
                    "cell '{}' has empty success_criteria".format(cell.name or cell.id)
                )
            if not cell.outputs_produced:
                critical_violations.append(
                    "cell '{}' has empty outputs_produced".format(cell.name or cell.id)
                )
        if critical_violations:
            raise Exception(
                "Plan validation failed: {} (this should be impossible after the tool_use schema enforcement; "
                "if you see this, the plan likely came from a stale persisted blob — re-create the workflow)".format(
                    "; ".join(critical_violations)
                )
            )

        max_layer = plan.get_max_layer()
        final_layer_cells = [c for c in plan.cells if c.layer == max_layer]

        has_final_result = any(
            "final_result" in cell.outputs_produced for cell in final_layer_cells
        )

        if not has_final_result:
            last_cell = final_layer_cells[-1] if final_layer_cells else plan.cells[-1]
            logger.warning(
                "No cell in final layer produces 'final_result', adding to '{}'".format(
                    last_cell.name
                )
            )
            last_cell.outputs_produced.append("final_result")

        # Parallel cells can't depend on each other; move violators to later layers
        max_iterations = 50
        for iteration in range(max_iterations):
            layers = plan.get_cells_by_layer()
            made_changes = False

            for layer_num in sorted(layers.keys()):
                layer_cells = layers[layer_num]
                if len(layer_cells) <= 1:
                    continue

                outputs_in_layer = {}
                for cell in layer_cells:
                    for output in cell.outputs_produced:
                        outputs_in_layer[output] = cell

                for cell in layer_cells:
                    for required_input in cell.inputs_required:
                        if required_input in outputs_in_layer:
                            producing_cell = outputs_in_layer[required_input]
                            if producing_cell != cell:
                                new_layer = layer_num + 1
                                logger.info(
                                    "Fixing same-layer dependency: Moving '{}' from layer {} to {} "
                                    "(needs '{}' from '{}')".format(
                                        cell.name,
                                        layer_num,
                                        new_layer,
                                        required_input,
                                        producing_cell.name,
                                    )
                                )
                                cell.layer = new_layer
                                for other_cell in plan.cells:
                                    if (
                                        other_cell.layer >= new_layer
                                        and other_cell != cell
                                    ):
                                        other_cell.layer += 1
                                made_changes = True
                                break
                    if made_changes:
                        break
                if made_changes:
                    break

            if not made_changes:
                break

            layers = plan.get_cells_by_layer()
            for layer_num in sorted(layers.keys()):
                layer_cells = layers[layer_num]
                for idx, cell in enumerate(
                    sorted(layer_cells, key=lambda c: c.sublayer_index), 1
                ):
                    cell.sublayer_index = idx

        if iteration == max_iterations - 1:
            logger.warning("Hit max iterations while fixing same-layer dependencies")

        layers = plan.get_cells_by_layer()
        for layer_num in sorted(layers.keys()):
            layer_cells = layers[layer_num]

            sublayer_indices = [c.sublayer_index for c in layer_cells]
            expected = list(range(1, len(layer_cells) + 1))
            if sorted(sublayer_indices) != expected:
                logger.warning(
                    "Layer {} has non-sequential sublayer indices: {}".format(
                        layer_num, sublayer_indices
                    )
                )
                for idx, cell in enumerate(layer_cells, 1):
                    cell.sublayer_index = idx

        # Check dependency chain: track variables available after each layer completes
        available_vars = {"user_input", "attached_file_ids"}

        for layer_num in sorted(layers.keys()):
            layer_cells = layers[layer_num]

            for cell in layer_cells:
                missing = set(cell.inputs_required) - available_vars
                if missing:
                    logger.warning(
                        "Cell '{}' (layer {}) requires unavailable inputs: {}".format(
                            cell.name, layer_num, missing
                        )
                    )

            for cell in layer_cells:
                available_vars.update(cell.outputs_produced)

        if plan.is_parallel_workflow():
            parallel_layers = [
                layer_num for layer_num, cells in layers.items() if len(cells) > 1
            ]
            logger.info(
                "Plan has {} layers with parallelization in layers: {}".format(
                    len(layers), parallel_layers
                )
            )
        else:
            logger.info("Plan has {} sequential layers".format(len(layers)))

        logger.info("Plan validation passed")


# Global planner instance
workflow_planner = WorkflowPlanner()
