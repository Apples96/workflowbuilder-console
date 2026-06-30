"""End-to-end exporter tests, covering the contract laid out in
``docs/workflow-package-contract.md``.

These cover the unit-level Tier-1 acceptance criteria: tarball
contains every expected file, no Jinja2 leakage, vendored client +
combined.py end up in the right place with the import rewrite
applied.

The Django smoke test (extract → pip install → manage.py check) is
in ``test_smoke_django_template.py`` and runs only when Django is
installed.
"""

from __future__ import annotations

import io
import tarfile
from pathlib import Path

import pytest

from api.exporter import build_deployed_app_tarball
from api.exporter.builder import derive_export_context


def _extract(buf: io.BytesIO, dest: Path) -> Path:
    """Extract the tar.gz to ``dest`` and return the top-level dir."""
    buf.seek(0)
    with tarfile.open(fileobj=buf, mode="r:gz") as tar:
        tar.extractall(dest)
    children = [p for p in dest.iterdir() if p.is_dir()]
    assert len(children) == 1, f"expected one top-level dir, got {children}"
    return children[0]


def test_export_returns_filename_and_buffer(saved_workflow_record):
    filename, buf = build_deployed_app_tarball(saved_workflow_record)
    assert filename.endswith(".tar.gz")
    assert "deployed-app-" in filename
    # The slug has to land in the filename so the user can tell two
    # exports apart in their downloads folder.
    assert "hello-world-workflow" in filename
    assert buf.getbuffer().nbytes > 0


@pytest.fixture
def extracted_export(tmp_path: Path, saved_workflow_record) -> Path:
    """Run the exporter once and yield the extracted top-level dir.

    Shared across the structural tests below to amortise the cost (a
    full export touches every file in the template).
    """
    _, buf = build_deployed_app_tarball(saved_workflow_record)
    return _extract(buf, tmp_path / "extracted")


def test_tarball_contains_all_expected_top_level_files(extracted_export: Path) -> None:
    expected = {
        "manage.py",
        "Dockerfile",
        "docker-compose.yml",
        "docker-compose-dev.yml",
        "gunicorn.conf.py",
        "requirements.txt",
        "start.sh",
        "start-worker.sh",
        "README.md",
        ".gitignore",
        ".env.json.example",
        "docker-api.env.example",
    }
    actual = {p.name for p in extracted_export.iterdir()}
    missing = expected - actual
    assert not missing, f"missing top-level files: {missing}"


def test_workflow_package_has_combined_and_paradigm_client(extracted_export: Path) -> None:
    pkg = extracted_export / "workflow_package"
    assert (pkg / "__init__.py").exists()
    assert (pkg / "combined.py").exists()
    assert (pkg / "paradigm_client.py").exists()
    assert (pkg / "requirements.txt").exists()


def test_combined_py_uses_relative_paradigm_import(extracted_export: Path) -> None:
    combined = (extracted_export / "workflow_package" / "combined.py").read_text()
    # Per the contract: rewrite to relative, never sys.modules / sys.path.
    assert "from .paradigm_client import ParadigmClient" in combined
    # And there must be no leftover top-level absolute import.
    for line in combined.splitlines():
        if line.strip().startswith("from paradigm_client "):
            pytest.fail(f"absolute paradigm_client import survived: {line!r}")


def test_paradigm_client_is_the_standalone_copy(extracted_export: Path) -> None:
    """Sanity-check that the vendored client is the standalone variant
    (not the builder's full client). The standalone file's docstring
    flags itself explicitly."""
    client = (extracted_export / "workflow_package" / "paradigm_client.py").read_text()
    assert "Standalone Paradigm API Client" in client


def test_settings_py_substitutes_workflow_name_and_slug(extracted_export: Path) -> None:
    settings = (extracted_export / "main" / "settings.py").read_text()
    assert 'WORKFLOW_NAME = "Hello World Workflow"' in settings
    assert 'WORKFLOW_SLUG = "hello-world-workflow"' in settings


def test_forms_py_lists_each_input_slot(extracted_export: Path) -> None:
    forms = (extracted_export / "runs" / "forms.py").read_text()
    # Each attached_files entry becomes a FileField slot with the
    # input filename as its label.
    assert "label=\"Input A\"" in forms
    assert "label=\"Input B\"" in forms


def test_no_jinja2_placeholder_leakage(extracted_export: Path) -> None:
    """Scan every text file (except .html templates) for ``{{ ... }}``.

    Catches the case where someone forgets to rename a file to ``.j2``
    or hand-writes a literal ``{{ … }}`` outside of an HTML template.
    """
    leaks = []
    for path in extracted_export.rglob("*"):
        if not path.is_file():
            continue
        if path.suffix in {".html", ".pyc"}:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if "{{ " in text and " }}" in text:
            leaks.append(path)
    assert not leaks, f"unrendered Jinja2 placeholders left in: {leaks}"


def test_export_rejects_workflow_with_no_cells(saved_workflow_record):
    saved_workflow_record["cells"] = []
    saved_workflow_record["plan"]["cells"] = []
    with pytest.raises(ValueError, match="no cells"):
        build_deployed_app_tarball(saved_workflow_record)


def test_export_rejects_cells_without_generated_code(saved_workflow_record):
    for cell in saved_workflow_record["cells"]:
        cell["generated_code"] = ""
    saved_workflow_record["plan"]["cells"] = saved_workflow_record["cells"]
    with pytest.raises(ValueError, match="no generated code"):
        build_deployed_app_tarball(saved_workflow_record)


def test_export_rejects_when_any_cell_lacks_generated_code(saved_workflow_record):
    """Locks in the any()->all() fix at builder.py:165. The previous any()
    let a single populated cell mask N empty siblings; all() correctly
    rejects the export when even one cell is missing code.
    """
    cell_a = saved_workflow_record["cells"][0]
    cell_b = {**cell_a, "step_number": 2, "generated_code": ""}
    saved_workflow_record["cells"] = [cell_a, cell_b]
    saved_workflow_record["plan"]["cells"] = saved_workflow_record["cells"]
    with pytest.raises(ValueError, match="no generated code"):
        build_deployed_app_tarball(saved_workflow_record)


def test_export_context_slug_is_filesystem_safe(saved_workflow_record):
    saved_workflow_record["name"] = "Crazy / Name @ With $ Stuff!!!"
    ctx = derive_export_context(saved_workflow_record)
    assert ctx.workflow_slug.replace("-", "").isalnum()
    assert " " not in ctx.workflow_slug
    assert "/" not in ctx.workflow_slug


def test_export_context_slot_name_is_python_identifier(saved_workflow_record):
    saved_workflow_record["attached_files"] = [
        {"id": 1, "filename": "1st_file.pdf", "name": "1st file"},
    ]
    ctx = derive_export_context(saved_workflow_record)
    slot = ctx.expected_input_files[0]["slot_name"]
    assert slot.isidentifier(), f"slot {slot!r} is not a Python identifier"


def test_workflow_name_with_quotes_does_not_break_settings_py(
    tmp_path: Path, saved_workflow_record
):
    """A workflow named with embedded quotes / backslashes must not produce
    a Python file with a syntax error. Regression for the BL2 SSTI / quote
    injection: tojson escapes the value, so the rendered settings.py is
    still valid Python and the embedded string is the literal name.
    """
    saved_workflow_record["name"] = 'Foo "Bar" \\baz'
    _, buf = build_deployed_app_tarball(saved_workflow_record)
    extracted = _extract(buf, tmp_path / "extracted")
    settings = (extracted / "main" / "settings.py").read_text()

    # The rendered file must parse as Python.
    import ast
    ast.parse(settings)

    # And the literal embedded name must round-trip.
    ns: dict = {}
    # Strip the env-dependent top of the file; we only want the WORKFLOW_NAME line.
    for line in settings.splitlines():
        if line.startswith("WORKFLOW_NAME"):
            exec(line, ns)
    assert ns["WORKFLOW_NAME"] == 'Foo "Bar" \\baz'


def test_filename_with_quotes_does_not_break_forms_py(
    tmp_path: Path, saved_workflow_record
):
    """An attached-file label with embedded quotes must not break forms.py."""
    saved_workflow_record["attached_files"] = [
        {"id": 1, "filename": 'evil ".pdf', "name": 'evil ".pdf'},
    ]
    _, buf = build_deployed_app_tarball(saved_workflow_record)
    extracted = _extract(buf, tmp_path / "extracted")
    forms_py = (extracted / "runs" / "forms.py").read_text()

    import ast
    ast.parse(forms_py)
