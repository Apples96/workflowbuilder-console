"""
Unit tests for the WorkflowPackageGenerator's optimizer-facing artefacts:
``eval_manifest.json`` and the bundled ``fixtures/`` directory.

These tests pin the manifest's wire format so a downstream optimizer can rely
on it. They also confirm that a missing baseline plan (e.g. a workflow that
hasn't been executed yet) gracefully degrades to the legacy ZIP layout
(no manifest, no fixtures) rather than failing the download.
"""

import io
import json
import zipfile
from pathlib import Path

import pytest

from api.workflow.generators.workflow_package import WorkflowPackageGenerator
from api.workflow.models import CellStatus, WorkflowCell, WorkflowPlan

pytestmark = pytest.mark.unit


@pytest.fixture
def baseline_plan():
    cell = WorkflowCell(
        name="Extract Holder",
        description="Extract the holder identification from the DC4",
        step_number=1,
        layer=1,
        sublayer_index=1,
        success_criteria=(
            "- Must return dict with 'holder_siret' key\n"
            "- siret must be a 14-character numeric string"
        ),
        inputs_required=["user_input", "attached_file_ids"],
        outputs_produced=["holder_siret"],
        paradigm_tools_used=["agent_query"],
        generated_code="async def execute_cell(context): return {'holder_siret': '123'}",
        status=CellStatus.COMPLETED,
        execution_time=4.2,
        evaluation_score=0.91,
        output_variables={"holder_siret": "12345678901234"},
    )
    plan = WorkflowPlan(
        description="UGAP DC4 sous-traitance check",
        cells=[cell],
        shared_context_schema={"holder_siret": "str: 14-digit SIRET"},
        baseline_user_input="check the DC4",
        baseline_attached_file_ids=[101, 202],
    )
    return plan


@pytest.fixture
def fake_fixture(tmp_path):
    p = tmp_path / "fake.pdf"
    p.write_bytes(b"%PDF-1.4 fake fixture content")
    return p


def _read_zip(buf: io.BytesIO) -> dict:
    """Helper: list files in the ZIP and parse the manifest if present."""
    buf.seek(0)
    with zipfile.ZipFile(buf) as zf:
        names = sorted(zf.namelist())
        manifest = None
        if "eval_manifest.json" in names:
            manifest = json.loads(zf.read("eval_manifest.json").decode())
        return {"names": names, "manifest": manifest, "zf_payload": buf.getvalue()}


class TestManifestEmission:
    def test_manifest_present_when_baseline_supplied(self, baseline_plan, fake_fixture):
        gen = WorkflowPackageGenerator(
            workflow_name="UGAP",
            workflow_description="check",
            workflow_code="# code",
            ui_config={"workflow_name": "UGAP", "files": []},
            baseline_plan=baseline_plan,
            fixtures=[{"file_id": 101, "filename": "fake.pdf", "path": fake_fixture}],
        )
        result = _read_zip(gen.generate_zip())
        assert "eval_manifest.json" in result["names"]
        assert "fixtures/fake.pdf" in result["names"]
        m = result["manifest"]
        assert m["version"] == WorkflowPackageGenerator.EVAL_MANIFEST_VERSION
        assert m["workflow"]["shared_context_schema"] == {"holder_siret": "str: 14-digit SIRET"}
        assert m["baseline"]["user_input"] == "check the DC4"
        assert m["baseline"]["attached_file_ids"] == [101, 202]
        assert m["baseline"]["total_execution_time"] == pytest.approx(4.2)
        assert len(m["cells"]) == 1
        assert m["cells"][0]["success_criteria"].startswith("- Must return")
        assert m["cells"][0]["paradigm_tools_used"] == ["agent_query"]
        assert m["baseline"]["cells"][0]["evaluation_score"] == pytest.approx(0.91)
        assert m["baseline"]["cells"][0]["reference_output_variables"] == {
            "holder_siret": "12345678901234"
        }

    def test_no_manifest_without_baseline(self):
        """Backwards compat: if a workflow hasn't been executed yet, ZIP still works."""
        gen = WorkflowPackageGenerator(
            workflow_name="X",
            workflow_description="x",
            workflow_code="# code",
            ui_config={"workflow_name": "X", "files": []},
            baseline_plan=None,
            fixtures=None,
        )
        result = _read_zip(gen.generate_zip())
        assert "eval_manifest.json" not in result["names"]
        # Still has the canonical runner files.
        assert "backend/workflow.py" in result["names"]
        assert "frontend/index.html" in result["names"]

    def test_missing_fixture_path_is_skipped_not_fatal(self, baseline_plan):
        """A fixture pointing at a deleted file should log + skip, not crash."""
        gen = WorkflowPackageGenerator(
            workflow_name="X",
            workflow_description="x",
            workflow_code="# code",
            ui_config={"workflow_name": "X", "files": []},
            baseline_plan=baseline_plan,
            fixtures=[{"file_id": 999, "filename": "ghost.pdf", "path": Path("/nonexistent/ghost.pdf")}],
        )
        result = _read_zip(gen.generate_zip())
        assert "eval_manifest.json" in result["names"]
        # The fixture entry is in the manifest but the bytes weren't bundled.
        assert "fixtures/ghost.pdf" not in result["names"]
        assert result["manifest"]["fixtures"] == [
            {"filename": "fixtures/ghost.pdf", "paradigm_file_id": 999}
        ]

    def test_fixture_filename_is_sanitized(self, baseline_plan, tmp_path):
        evil = tmp_path / "weird name with spaces!.pdf"
        evil.write_bytes(b"data")
        gen = WorkflowPackageGenerator(
            workflow_name="X",
            workflow_description="x",
            workflow_code="# code",
            ui_config={"workflow_name": "X", "files": []},
            baseline_plan=baseline_plan,
            fixtures=[{"file_id": 1, "filename": "../../etc/passwd", "path": evil}],
        )
        result = _read_zip(gen.generate_zip())
        # No fixture path escapes the fixtures/ directory.
        assert all(not n.startswith("fixtures/..") for n in result["names"])
        assert all(".." not in n for n in result["names"] if n.startswith("fixtures/"))
