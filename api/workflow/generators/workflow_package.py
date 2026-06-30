"""
Workflow Package Generator
===========================

This module generates standalone workflow runner packages (ZIP files) containing:
- Frontend (HTML/CSS/JS with jsPDF for PDF generation)
- Backend (FastAPI server)
- Workflow code
- Paradigm client
- Docker configuration
- Documentation (bilingual FR/EN)
- ``eval_manifest.json`` (when a baseline plan is provided): a machine-readable
  description of every cell's success_criteria, dependency graph, and the
  per-cell baseline timings/scores from the workflow's first successful run.
- ``fixtures/`` (when local fixture copies are available): the user's original
  input examples, so an external optimizer can re-run the workflow against the
  same inputs without re-uploading.

The generated package can be deployed independently by clients.
"""

import io
import json as _json
import logging
import re
import zipfile
from datetime import datetime
from typing import Any, Dict, List, Optional
from pathlib import Path

from ..models import WorkflowPlan

logger = logging.getLogger(__name__)


class WorkflowPackageGenerator:
    """
    Generates a complete standalone workflow package as a ZIP file.

    The package includes everything needed to run the workflow independently:
    - Frontend with dynamic UI and PDF generation
    - Backend API server
    - Workflow execution code
    - Docker configuration
    - Comprehensive documentation
    - Optional ``eval_manifest.json`` + ``fixtures/`` for optimizer consumption
    """

    EVAL_MANIFEST_VERSION = "1.0"

    def __init__(
        self,
        workflow_name: str,
        workflow_description: str,
        workflow_code: str,
        ui_config: Dict[str, Any],
        baseline_plan: Optional[WorkflowPlan] = None,
        fixtures: Optional[List[Dict[str, Any]]] = None,
    ):
        """
        Initialize the package generator.

        Args:
            workflow_name: Human-readable name for the workflow
            workflow_description: Brief description of what the workflow does
            workflow_code: The Python code of the workflow (execute_workflow function)
            ui_config: UI configuration (files, text input requirements, etc.)
            baseline_plan: Post-execution plan snapshot. When supplied, the ZIP
                will include an ``eval_manifest.json`` with per-cell metadata
                (success_criteria, depends_on, etc.) and baseline metrics
                (execution_time, evaluation_score, output_variables) derived
                from the first successful run.
            fixtures: List of ``{"file_id": int, "filename": str, "path": Path}``
                dicts pointing at local copies of the user's original input files.
                Each one gets bundled under ``fixtures/`` in the ZIP. Skipped
                silently if the source path is missing or unreadable.
        """
        # Sanitize name: collapse whitespace to single space, remove control characters
        self.workflow_name = re.sub(r'\s+', ' ', workflow_name).strip()[:80]
        self.workflow_description = re.sub(r'[\r\n]+', ' ', workflow_description).strip()
        self.workflow_code = workflow_code
        self.ui_config = ui_config
        self.baseline_plan = baseline_plan
        self.fixtures = fixtures or []
        self.templates_dir = Path(__file__).parent.parent / "templates" / "workflow_runner"

    def generate_zip(self) -> io.BytesIO:
        """
        Generate the complete package as a ZIP file in memory.

        Returns:
            BytesIO: In-memory ZIP file ready to download
        """
        zip_buffer = io.BytesIO()

        with zipfile.ZipFile(zip_buffer, 'w', zipfile.ZIP_DEFLATED) as zip_file:
            # Frontend files
            self._add_frontend_files(zip_file)

            # Backend files
            self._add_backend_files(zip_file)

            # Docker configuration
            self._add_docker_files(zip_file)

            # Documentation
            self._add_documentation(zip_file)

            # Configuration files
            self._add_config_files(zip_file)

            # Optimizer-facing artefacts. Both are best-effort: a missing
            # baseline_plan or unreadable fixture source must not break a
            # download — the ZIP without them is the same useful runner as
            # before this feature.
            if self.baseline_plan is not None:
                try:
                    self._add_eval_manifest(zip_file)
                except Exception as exc:
                    logger.warning("Failed to emit eval_manifest.json: %s", exc)
            if self.fixtures:
                try:
                    self._add_fixtures(zip_file)
                except Exception as exc:
                    logger.warning("Failed to bundle fixtures: %s", exc)

        zip_buffer.seek(0)
        return zip_buffer

    def _add_frontend_files(self, zip_file: zipfile.ZipFile):
        """Add frontend files (HTML, config) to the ZIP"""

        # Read and customize index.html template
        index_html_path = self.templates_dir / "frontend_index.html"
        with open(index_html_path, 'r', encoding='utf-8') as f:
            index_html = f.read()

        # Replace placeholders
        index_html = index_html.replace('{{WORKFLOW_NAME}}', self.workflow_name)
        index_html = index_html.replace('{{WORKFLOW_DESCRIPTION}}', self.workflow_description)

        zip_file.writestr('frontend/index.html', index_html)

        # Create config.json
        import json
        config_json = json.dumps(self.ui_config, indent=2, ensure_ascii=False)
        zip_file.writestr('frontend/config.json', config_json)

    def _add_backend_files(self, zip_file: zipfile.ZipFile):
        """Add backend files (main.py, workflow.py, etc.) to the ZIP"""

        # Read and customize main.py template
        main_py_path = self.templates_dir / "backend_main.py"
        with open(main_py_path, 'r', encoding='utf-8') as f:
            main_py = f.read()

        # Replace placeholders
        main_py = main_py.replace('{{WORKFLOW_NAME}}', self.workflow_name)

        zip_file.writestr('backend/main.py', main_py)

        # Add workflow.py (the generated workflow code)
        zip_file.writestr('backend/workflow.py', self.workflow_code)

        # Add paradigm_client.py (standalone client)
        paradigm_client_path = Path(__file__).parent.parent.parent / "paradigm_client_standalone.py"
        with open(paradigm_client_path, 'r', encoding='utf-8') as f:
            paradigm_client_code = f.read()

        zip_file.writestr('backend/paradigm_client.py', paradigm_client_code)

        # Add requirements.txt
        requirements_path = self.templates_dir / "requirements.txt"
        with open(requirements_path, 'r', encoding='utf-8') as f:
            requirements = f.read()

        zip_file.writestr('backend/requirements.txt', requirements)

    def _add_docker_files(self, zip_file: zipfile.ZipFile):
        """Add Docker configuration files to the ZIP"""

        # Add Dockerfile
        dockerfile_path = self.templates_dir / "Dockerfile"
        with open(dockerfile_path, 'r', encoding='utf-8') as f:
            dockerfile = f.read()

        zip_file.writestr('Dockerfile', dockerfile)

        # Read and customize docker-compose.yml
        compose_path = self.templates_dir / "docker-compose.yml"
        with open(compose_path, 'r', encoding='utf-8') as f:
            compose_yml = f.read()

        # Create container name from workflow name (sanitize for YAML/Docker compatibility)
        container_name = re.sub(r'[^a-z0-9]+', '-', self.workflow_name.lower()).strip('-')[:50]
        compose_yml = compose_yml.replace('{{CONTAINER_NAME}}', f'workflow-{container_name}')

        zip_file.writestr('docker-compose.yml', compose_yml)

    def _add_documentation(self, zip_file: zipfile.ZipFile):
        """Add README and other documentation to the ZIP"""

        # Read and customize README.md template
        readme_path = self.templates_dir / "README.md"
        with open(readme_path, 'r', encoding='utf-8') as f:
            readme = f.read()

        # Replace placeholders
        readme = readme.replace('{{WORKFLOW_NAME}}', self.workflow_name)
        readme = readme.replace('{{WORKFLOW_DESCRIPTION}}', self.workflow_description)
        readme = readme.replace('{{GENERATION_DATE}}', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))

        zip_file.writestr('README.md', readme)

    def _add_config_files(self, zip_file: zipfile.ZipFile):
        """Add configuration files (.env.example, .gitignore) to the ZIP"""

        # Add .env.example
        env_example_path = self.templates_dir / ".env.example"
        with open(env_example_path, 'r', encoding='utf-8') as f:
            env_example = f.read()

        zip_file.writestr('.env.example', env_example)

        # Create .gitignore
        gitignore_content = """# Environment variables
.env

# Python
__pycache__/
*.py[cod]
*$py.class
*.so
.Python
venv/
env/
ENV/

# IDEs
.vscode/
.idea/
*.swp
*.swo

# OS
.DS_Store
Thumbs.db

# Docker
*.log
"""
        zip_file.writestr('.gitignore', gitignore_content)


    # ------------------------------------------------------------------
    # Optimizer-facing manifest + fixtures
    # ------------------------------------------------------------------

    def _add_eval_manifest(self, zip_file: zipfile.ZipFile) -> None:
        """Write a structured manifest describing every cell + baseline metrics.

        Layout matches the schema in the optimizer-readiness plan: an external
        optimizer (or the existing ``tests/eval`` runner extended for packaged
        workflows) can load this without inspecting the Python code.
        """
        plan = self.baseline_plan
        assert plan is not None  # caller checks; this keeps type-checkers happy

        cells_meta: List[Dict[str, Any]] = []
        baseline_cells: List[Dict[str, Any]] = []
        total_execution_time = 0.0
        captured_at = datetime.utcnow().isoformat() + "Z"

        for cell in plan.cells:
            cells_meta.append({
                "id": cell.id,
                "step_number": cell.step_number,
                "name": cell.name,
                "description": cell.description,
                "code_description": cell.code_description,
                "success_criteria": cell.success_criteria,
                "layer": cell.layer,
                "sublayer_index": cell.sublayer_index,
                "display_step": cell.get_display_step(),
                "depends_on": list(cell.depends_on or []),
                "inputs_required": list(cell.inputs_required or []),
                "outputs_produced": list(cell.outputs_produced or []),
                "paradigm_tools_used": list(cell.paradigm_tools_used or []),
            })

            cell_status = cell.status.value if hasattr(cell.status, "value") else str(cell.status)
            cell_baseline: Dict[str, Any] = {
                "id": cell.id,
                "name": cell.name,
                "status": cell_status,
                "execution_time": cell.execution_time,
                "evaluation_score": cell.evaluation_score,
                "evaluation_attempts": cell.evaluation_attempts,
                "reference_output_variables": _safe_jsonable(cell.output_variables),
            }
            baseline_cells.append(cell_baseline)
            if isinstance(cell.execution_time, (int, float)):
                total_execution_time += float(cell.execution_time)

        manifest = {
            "version": self.EVAL_MANIFEST_VERSION,
            "workflow": {
                "name": self.workflow_name,
                "description": self.workflow_description,
                "shared_context_schema": dict(plan.shared_context_schema or {}),
                "output_example": plan.output_example,
            },
            "cells": cells_meta,
            "baseline": {
                "captured_at": captured_at,
                "total_execution_time": total_execution_time if total_execution_time > 0 else None,
                "user_input": plan.baseline_user_input,
                "attached_file_ids": list(plan.baseline_attached_file_ids or []),
                "cells": baseline_cells,
            },
            "fixtures": [
                {
                    "filename": "fixtures/{}".format(_sanitize_zip_path(fx.get("filename", "fixture"))),
                    "paradigm_file_id": fx.get("file_id"),
                }
                for fx in self.fixtures
            ],
        }

        zip_file.writestr(
            "eval_manifest.json",
            _json.dumps(manifest, indent=2, ensure_ascii=False, default=str),
        )

    def _add_fixtures(self, zip_file: zipfile.ZipFile) -> None:
        """Copy each captured fixture file into a top-level ``fixtures/`` dir.

        Source paths come from the upload-time fixture cache. Any individual
        fixture that's missing or unreadable is logged and skipped, never
        raised — the ZIP is still useful without one specific input file.
        """
        for fx in self.fixtures:
            src = fx.get("path")
            filename = fx.get("filename") or "fixture"
            if not src:
                continue
            try:
                src_path = Path(src)
                if not src_path.is_file():
                    logger.warning("Fixture source missing: %s", src_path)
                    continue
                arcname = "fixtures/{}".format(_sanitize_zip_path(filename))
                zip_file.writestr(arcname, src_path.read_bytes())
            except OSError as exc:
                logger.warning("Failed to bundle fixture %s: %s", filename, exc)


def _safe_jsonable(value: Any) -> Any:
    """Coerce arbitrary cell output_variables into something json-serialisable.

    Cell outputs are already dict-shaped at runtime, but they can contain
    objects (numpy arrays, datetime, custom classes). We do a defensive round
    trip — any non-serialisable leaf falls back to its ``repr``.
    """
    if value is None:
        return None
    try:
        # Round-trip through the standard encoder with default=str so
        # un-serialisable leaves degrade gracefully instead of failing the
        # whole manifest.
        return _json.loads(_json.dumps(value, default=str))
    except Exception:
        return repr(value)


_ZIP_PATH_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


def _sanitize_zip_path(name: str) -> str:
    """Normalise a fixture filename for safe placement inside the ZIP."""
    base = name.split("/")[-1].split("\\")[-1]
    cleaned = _ZIP_PATH_UNSAFE.sub("_", base).strip("._") or "fixture"
    return cleaned[:200]


def generate_ui_config_simple(workflow_name: str, workflow_description: str, file_count: int = 1) -> Dict[str, Any]:
    """
    Generate a simple UI configuration for prototyping.

    This is a basic configuration generator for testing.
    Later, we'll use Claude to analyze the workflow code and generate this automatically.

    Args:
        workflow_name: Name of the workflow
        workflow_description: Brief description
        file_count: Number of files to upload (default: 1)

    Returns:
        Dict containing UI configuration
    """
    files = []
    for i in range(file_count):
        files.append({
            "key": f"document_{i+1}",
            "label": f"Document {i+1}",
            "description": f"Upload document {i+1} for analysis",
            "required": True,
            "accept": ".pdf,.doc,.docx,.txt"
        })

    return {
        "workflow_name": workflow_name,
        "workflow_description": workflow_description,
        "requires_text_input": True,
        "text_input_label": "Entrez votre question",
        "text_input_placeholder": "Que voulez-vous analyser dans les documents ?",
        "requires_files": file_count > 0,
        "files": files
    }
