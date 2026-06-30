"""Vendor the workflow's executable code into the deployed-app tarball.

Two artifacts land under ``workflow_package/``:

  - ``combined.py`` — the planner-generated, combiner-stitched async
    workflow. The combiner currently emits
    ``from paradigm_client import ParadigmClient`` (a top-level
    import). Inside the deployed app, the package lives one level
    down, so this rewrite swaps it to a relative import:
    ``from .paradigm_client import ParadigmClient``.

  - ``paradigm_client.py`` — copied verbatim from
    ``api/paradigm_client_standalone.py``, the self-contained client
    that has zero dependencies on the builder repo.

Per the contract doc, we deliberately do NOT inject anything into
``sys.modules`` or ``sys.path``. The relative-import rewrite is the
single place where we cross the workflow/Django boundary.
"""

from __future__ import annotations

import re
from pathlib import Path

# Source of the standalone client, vendored at export time.
_STANDALONE_CLIENT_PATH = (
    Path(__file__).resolve().parent.parent / "paradigm_client_standalone.py"
)

# Match every absolute reference to the ``paradigm_client`` module that the
# combiner could plausibly emit. Anchored to the start of a (logical) line
# via MULTILINE so quoted text inside a docstring is left alone. ``\b``
# guards against substring matches like ``my_paradigm_client``.
#
# Three forms we have to rewrite:
#   1. ``from paradigm_client import X``        -> ``from .paradigm_client import X``
#   2. ``import paradigm_client``               -> ``from . import paradigm_client``
#   3. ``import paradigm_client as pc``         -> ``from . import paradigm_client as pc``
_FROM_IMPORT_REWRITE = re.compile(
    r"^(?P<indent>[ \t]*)from\s+paradigm_client\b(?P<rest>\s+import\s+)",
    re.MULTILINE,
)
_BARE_IMPORT_REWRITE = re.compile(
    r"^(?P<indent>[ \t]*)import\s+paradigm_client\b(?P<alias>\s+as\s+\w+)?",
    re.MULTILINE,
)


def rewrite_paradigm_import(combined_code: str) -> str:
    """Swap absolute ``paradigm_client`` imports to relative imports.

    Handles ``from paradigm_client import …``, bare ``import paradigm_client``,
    and aliased ``import paradigm_client as pc``. Idempotent — already-rewritten
    code (``from .paradigm_client import …``) is left alone because the regexes
    require ``paradigm_client`` to start the module path. Tested in
    ``tests/exporter/test_vendoring.py``.
    """
    rewritten = _FROM_IMPORT_REWRITE.sub(
        lambda m: f"{m.group('indent')}from .paradigm_client{m.group('rest')}",
        combined_code,
    )
    rewritten = _BARE_IMPORT_REWRITE.sub(
        lambda m: f"{m.group('indent')}from . import paradigm_client{m.group('alias') or ''}",
        rewritten,
    )
    return rewritten


def write_workflow_package(
    output_root: Path,
    combined_code: str,
    *,
    standalone_client_path: Path = _STANDALONE_CLIENT_PATH,
) -> None:
    """Write ``combined.py`` and ``paradigm_client.py`` into the package.

    Assumes ``render_template_tree`` already laid down
    ``workflow_package/__init__.py`` and ``requirements.txt``; this
    function only adds the two files that depend on the specific
    workflow being exported.
    """
    pkg = output_root / "workflow_package"
    pkg.mkdir(parents=True, exist_ok=True)

    rewritten = rewrite_paradigm_import(combined_code)
    (pkg / "combined.py").write_text(rewritten, encoding="utf-8")

    if not standalone_client_path.exists():
        # If somebody moves/renames the source file, fail the export
        # rather than ship a broken tarball.
        raise FileNotFoundError(
            f"Vendored Paradigm client not found at {standalone_client_path}. "
            "Update api/exporter/vendoring.py if the source moved."
        )
    (pkg / "paradigm_client.py").write_text(
        standalone_client_path.read_text(encoding="utf-8"),
        encoding="utf-8",
    )


# Source location of the reporting package, vendored at export time.
_REPORTING_PACKAGE_PATH = Path(__file__).resolve().parent.parent / "reporting"

# Rewrite ``from api.reporting.X`` → ``from .X`` so the package works under
# its new dotted path inside the deployed app.
_REPORTING_FROM_REWRITE = re.compile(
    r"^(?P<indent>[ \t]*)from\s+api\.reporting(?P<rest>(\.[\w.]+)?\s+import\s+)",
    re.MULTILINE,
)


def _rewrite_reporting_imports(source: str) -> str:
    """Make absolute ``from api.reporting...`` imports relative.

    Idempotent: code that already uses relative imports (``from .payload import ...``)
    is left alone because the regex anchors on ``api.reporting``.
    """

    def repl(m: re.Match) -> str:
        indent = m.group("indent")
        rest = m.group("rest")  # e.g. ``.payload import X`` or `` import X``
        body = rest.lstrip()
        if body.startswith("."):
            body = body[1:]
        if body.startswith("import"):
            return f"{indent}from . {body}"
        return f"{indent}from .{body}"

    return _REPORTING_FROM_REWRITE.sub(repl, source)


def write_reporting_package(output_root: Path) -> None:
    """Copy ``api/reporting/*.py`` into ``<out>/runs/reporting/`` with rewritten imports.

    The package's intra-package imports already use relative form (``from .payload``),
    so the rewrite is a defensive no-op for those. Any future absolute import
    of the form ``from api.reporting...`` would be rewritten on the fly.
    """
    if not _REPORTING_PACKAGE_PATH.is_dir():
        raise FileNotFoundError(
            f"Reporting package not found at {_REPORTING_PACKAGE_PATH}. "
            "Update api/exporter/vendoring.py if it moved."
        )
    target = output_root / "runs" / "reporting"
    target.mkdir(parents=True, exist_ok=True)
    for src in _REPORTING_PACKAGE_PATH.glob("*.py"):
        rewritten = _rewrite_reporting_imports(src.read_text(encoding="utf-8"))
        (target / src.name).write_text(rewritten, encoding="utf-8")
