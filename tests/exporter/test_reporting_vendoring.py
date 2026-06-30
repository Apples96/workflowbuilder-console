"""Why: the deployed app's ability to serve identical reports depends on
the exporter actually shipping the reporting package. A silent miss here
would surface only when a deployed app crashes on first download."""

import importlib
import importlib.util
import sys
from pathlib import Path

import pytest

from api.exporter.vendoring import write_reporting_package

pytestmark = pytest.mark.unit


def test_write_reporting_package_copies_all_modules(tmp_path: Path):
    """Why: every reporting module must land in the tarball; missing one
    breaks render_report at runtime in the deployed app."""
    out = tmp_path / "deployed_app_root"
    out.mkdir()
    write_reporting_package(out)
    pkg = out / "runs" / "reporting"
    assert pkg.is_dir()
    for name in [
        "__init__.py",
        "payload.py",
        "markdown.py",
        "render_pdf.py",
        "render_docx.py",
        "bundling.py",
    ]:
        assert (pkg / name).is_file(), f"missing in vendored package: {name}"


def test_vendored_package_imports_with_rewritten_relative_paths(tmp_path: Path):
    """Why: the exporter rewrites ``from api.reporting.X`` → ``from .X``;
    if any import is missed, ``import runs.reporting`` blows up at runtime."""
    out = tmp_path / "deployed_app_root"
    out.mkdir()
    write_reporting_package(out)

    # Make ``runs`` importable from tmp_path.
    (out / "runs" / "__init__.py").write_text("")
    sys.path.insert(0, str(out))
    try:
        # Clear any cached import of the package name.
        for k in list(sys.modules):
            if k.startswith("runs"):
                del sys.modules[k]
        spec = importlib.util.find_spec("runs.reporting")
        assert spec is not None, "spec not found"
        mod = importlib.import_module("runs.reporting")
        assert callable(mod.render_report)
        assert callable(mod.bundle_reports)
    finally:
        sys.path.remove(str(out))
        for k in list(sys.modules):
            if k.startswith("runs"):
                del sys.modules[k]
