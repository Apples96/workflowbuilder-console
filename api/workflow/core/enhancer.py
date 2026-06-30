import logging
import re as re_module
from typing import Dict, Any, List, Optional, Union

from ...clients import create_anthropic_client
from ...config import settings
from ..prompts.loader import PromptLoader

logger = logging.getLogger(__name__)


def load_enhancement_prompt() -> str:
    """Load the workflow enhancement prompt template from markdown file."""
    return PromptLoader.load_optional("enhancer")


class WorkflowEnhancer:
    """Enhances raw workflow descriptions into detailed, actionable specifications using Claude AI."""

    def __init__(self, anthropic_client=None):
        self.anthropic_client = anthropic_client or create_anthropic_client()
        self._enhancement_prompt = None

    @property
    def enhancement_prompt(self) -> str:
        """Get the enhancement prompt, loading it lazily on first access."""
        if self._enhancement_prompt is None:
            self._enhancement_prompt = load_enhancement_prompt()

            if not self._enhancement_prompt:
                logger.warning("⚠️ Using fallback enhancement prompt")
                self._enhancement_prompt = self._get_fallback_prompt()

        return self._enhancement_prompt

    def _get_fallback_prompt(self) -> str:
        """Return a minimal fallback prompt if the main prompt file cannot be loaded."""
        return """You are an AI assistant that helps create detailed workflow descriptions.

Your task is to enhance the user's workflow description into clear, specific steps.

CRITICAL RULES:
1. Respond in the EXACT SAME LANGUAGE as the user's input
2. Break down workflows into specific steps
3. Identify operations that can run in parallel for better performance
4. Preserve ALL details from the original description

For each step, use this format:

STEP X: [Detailed description of what needs to be done]

QUESTIONS AND LIMITATIONS: [List any unclear points or missing information]

Enhance this workflow description:"""

    def _inject_tools_into_enhancer_prompt(self, prompt: str, available_tools) -> str:
        """Replace hardcoded tools section in enhancer prompt with discovered tools."""
        native_tools = getattr(available_tools, "native_tools", [])
        mcp_tools = getattr(available_tools, "mcp_tools", [])

        # Build tool names list
        tool_parts = []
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
            tool_parts.append("{} ({})".format(name, desc or name))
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
            tool_parts.append("[MCP] {} ({})".format(name, desc or name))

        if not tool_parts:
            return prompt

        replacement = "## AVAILABLE PARADIGM TOOLS\n\n"
        replacement += "The following tools are available for document operations. "
        replacement += (
            "The planner and code generator will select the appropriate tool — "
        )
        replacement += (
            "your job is to describe the OPERATION, not which tool to use.\n\n"
        )
        replacement += "Available tools: {}\n".format(", ".join(tool_parts))

        # Replace the existing section
        pattern = r"## AVAILABLE PARADIGM TOOLS.*?(?=\n## [A-Z]|\Z)"
        if re_module.search(pattern, prompt, re_module.DOTALL):
            result = re_module.sub(
                pattern, replacement.rstrip(), prompt, count=1, flags=re_module.DOTALL
            )
            logger.info(
                "Injected {} tools into enhancer prompt".format(len(tool_parts))
            )
            return result

        return prompt

    async def enhance_workflow_description(
        self,
        user_content: Union[str, List[Dict[str, Any]]],
        output_example: Optional[str] = None,
        available_tools=None,
    ) -> Dict[str, Any]:
        """Enhance a raw workflow description into a detailed, actionable specification.

        ``user_content`` is either typed/text-file description text (a ``str``,
        wrapped as ``"Raw workflow description: …"``) or a list of Claude content
        blocks built from an uploaded PDF/Word document, in which case the blocks
        are sent as-is so Claude reads the document natively. ``output_example``
        is appended in both cases.
        """
        try:
            # Inject discovered tools into the enhancer prompt if available
            prompt = self.enhancement_prompt
            if available_tools:
                prompt = self._inject_tools_into_enhancer_prompt(
                    prompt, available_tools
                )

            # Normalize to a content-block list so document and text inputs share
            # one assembly path; the output_example is appended as a final block.
            if isinstance(user_content, str):
                content: List[Dict[str, Any]] = [
                    {
                        "type": "text",
                        "text": "Raw workflow description: {}".format(user_content),
                    }
                ]
                log_summary = user_content[:100]
            else:
                content = list(user_content)
                log_summary = "<uploaded description document>"

            if output_example:
                example_text = "\n\n## USER-PROVIDED OUTPUT EXAMPLE\n"
                example_text += "The user has provided the following example of their desired output format. "
                example_text += "Use this to understand the FORMAT, STRUCTURE, and LEVEL OF DETAIL expected:\n\n"
                example_text += "```\n{}\n```\n\n".format(output_example)
                example_text += "Incorporate insights from this example into your step descriptions, especially for the final step."
                content.append({"type": "text", "text": example_text})

            logger.info(f"🔄 Enhancing workflow description: {log_summary}...")

            response = self.anthropic_client.messages.create(
                model=settings.anthropic_model,
                max_tokens=12000,  # Increased for complex workflows
                system=[
                    {
                        "type": "text",
                        "text": prompt,
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
                messages=[{"role": "user", "content": content}],
            )

            result_text = response.content[0].text.strip()

            if not result_text:
                if isinstance(user_content, str):
                    # Typed/text-file input: the original text is a faithful
                    # fallback (it IS the real description), so reuse it.
                    logger.warning(
                        "⚠️ Empty enhancement result, using original description"
                    )
                    result_text = user_content
                else:
                    # A document input has no text equivalent to fall back to.
                    # Substituting a placeholder would silently feed a meaningless
                    # description into parallelization parsing and the planner —
                    # fail loudly instead (CLAUDE.md: fail loudly).
                    raise ValueError(
                        "Enhancement returned empty output for the uploaded "
                        "description document; cannot proceed without a description."
                    )

            logger.info(f"✅ Enhanced workflow description ({len(result_text)} chars)")

            parallelization_info = self._parse_parallelization_info(result_text)
            logger.info(
                f"✅ Parallelization: {parallelization_info['total_layers']} layers, {parallelization_info['parallel_steps_count']} parallel steps"
            )

            extracted = self._extract_questions_and_warnings(result_text)
            logger.info(
                f"✅ Extracted {len(extracted['questions'])} question(s) and {len(extracted['warnings'])} warning(s)"
            )

            return {
                "enhanced_description": result_text,
                "questions": extracted["questions"],
                "warnings": extracted["warnings"],
                "parallelization_info": parallelization_info,
            }

        except Exception as e:
            error_msg = f"Workflow description enhancement failed: {str(e)}"
            logger.error(f"❌ {error_msg}")
            raise Exception(error_msg) from e

    def _extract_questions_and_warnings(self, result_text: str) -> Dict[str, list]:
        """Extract questions and warnings from 'QUESTIONS AND LIMITATIONS:' sections."""
        import re

        questions = []
        warnings = []

        try:
            pattern = (
                r"QUESTIONS\s+(?:AND|ET)\s+LIMITATIONS:\s*\n?"
                r"(.*?)"
                r"(?=\n\s*(?:STEP|ÉTAPE|LAYER|COUCHE|---|PARALLELIZATION|SYNTHÈSE|QUESTIONS\s+(?:AND|ET)\s+LIMITATIONS:)|\Z)"
            )
            matches = re.findall(pattern, result_text, re.IGNORECASE | re.DOTALL)

            for match in matches:
                content = match.strip()

                if not content:
                    continue

                none_patterns = [r"^\s*none\.?\s*$", r"^\s*aucune?\.?\s*$"]
                is_none = any(
                    re.match(pat, content, re.IGNORECASE) for pat in none_patterns
                )
                if is_none:
                    continue

                if "AMBIGUITY DETECTED" in content.upper() or "⚠️" in content:
                    warnings.append(content)

                numbered_questions = re.findall(
                    r"^\s*\d+\.\s*(.+)$", content, re.MULTILINE
                )

                if numbered_questions:
                    questions.extend(
                        [q.strip() for q in numbered_questions if q.strip()]
                    )
                elif content and not any(
                    re.match(pat, content, re.IGNORECASE) for pat in none_patterns
                ):
                    if content not in warnings:
                        if (
                            "AMBIGUITY DETECTED" not in content.upper()
                            and "⚠️" not in content
                        ):
                            questions.append(content)

        except Exception as e:
            logger.warning(f"Failed to extract questions and warnings: {e}")

        return {"questions": questions, "warnings": warnings}

    def _parse_parallelization_info(self, result_text: str) -> Dict[str, Any]:
        """Parse parallelization metadata from the layer-structured LLM response."""
        info = {
            "total_layers": 1,
            "parallel_layers": 0,
            "parallel_steps_count": 0,
            "parallel_steps": [],
            "has_parallelization": False,
        }

        try:
            import re

            layer_matches = re.findall(r"LAYER\s+(\d+)", result_text, re.IGNORECASE)
            if layer_matches:
                info["total_layers"] = max(int(m) for m in layer_matches)

            parallel_layer_matches = re.findall(
                r"LAYER\s+\d+\s*\(PARALLEL\)", result_text, re.IGNORECASE
            )
            info["parallel_layers"] = len(parallel_layer_matches)

            step_matches = re.findall(r"STEP\s+(\d+\.\d+)", result_text, re.IGNORECASE)
            info["parallel_steps"] = step_matches

            layer_step_counts = {}
            for step in step_matches:
                layer = step.split(".")[0]
                layer_step_counts[layer] = layer_step_counts.get(layer, 0) + 1

            info["parallel_steps_count"] = sum(
                count for count in layer_step_counts.values() if count > 1
            )

            info["has_parallelization"] = info["parallel_layers"] > 0

            if "PARALLELIZATION SUMMARY" in result_text.upper():
                summary_section = result_text.upper().split("PARALLELIZATION SUMMARY")[
                    1
                ]

                total_match = re.search(r"TOTAL LAYERS:\s*(\d+)", summary_section)
                if total_match:
                    info["total_layers"] = int(total_match.group(1))

                parallel_match = re.search(r"PARALLEL LAYERS:\s*(\d+)", summary_section)
                if parallel_match:
                    info["parallel_layers"] = int(parallel_match.group(1))

        except Exception as e:
            logger.warning(f"Failed to parse parallelization info: {e}")

        return info
