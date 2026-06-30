"""Jinja2-over-directory-walk templater.

Convention (locked by `docs/workflow-package-contract.md`):

- Files ending in ``.j2`` are rendered with the export context and
  written without the suffix.
- Filenames are themselves passed through Jinja2 once so a directory
  can be named ``{{ workflow_slug }}/`` if needed (none currently are
  — included for forward compatibility).
- Every other file is copied byte-for-byte. This lets us drop binaries
  (logos, fonts, sample PDFs) into the template without having to mark
  them as "do not render".

The renderer raises on undefined variables (Jinja2's
``StrictUndefined``) so a typo in the template fails the export
loudly instead of silently leaving ``""`` behind.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any, Dict, Iterable

from jinja2 import Environment, FileSystemLoader, StrictUndefined

# Filename suffix that marks a file for rendering.
RENDER_SUFFIX = ".j2"


def _make_env(template_root: Path) -> Environment:
    """Configure a Jinja2 env that mirrors filesystem layout 1:1.

    StrictUndefined surfaces missing context keys at export time
    rather than at deploy time, where a half-rendered settings.py
    would be a much bigger headache.
    """
    return Environment(
        loader=FileSystemLoader(str(template_root)),
        undefined=StrictUndefined,
        keep_trailing_newline=True,
        autoescape=False,  # we render shell / Python / YAML, not HTML
    )


def _render_filename(env: Environment, name: str, context: Dict[str, Any]) -> str:
    """Run a single Jinja2 pass over a filename.

    Cheap (no IO) but catches the same template errors as content
    rendering, so the caller doesn't have to special-case missing
    context keys.
    """
    if "{{" not in name and "{%" not in name:
        return name
    return env.from_string(name).render(**context)


def _iter_files(root: Path) -> Iterable[Path]:
    """Yield every regular file under ``root``, ordered for determinism.

    Determinism matters for the Tier-1 'tarball is reproducible' test;
    we'd rather not chase phantom diffs caused by FS iteration order.
    """
    for path in sorted(root.rglob("*")):
        if path.is_file():
            yield path


def render_template_tree(
    template_root: Path,
    output_root: Path,
    context: Dict[str, Any],
) -> None:
    """Walk ``template_root`` and materialise it into ``output_root``.

    Parameters
    ----------
    template_root
        The on-disk template directory (e.g. ``deployed-app-template/``).
    output_root
        Where to write the rendered files. Must be empty or non-existent;
        the exporter creates it under a fresh temp dir for each call so
        that contract is naturally satisfied.
    context
        Substitution variables: ``workflow_name``, ``workflow_slug``,
        ``expected_input_files``, ``output_rendering_hint``,
        ``default_admin_email``. The full set is enforced by
        StrictUndefined.
    """
    template_root = template_root.resolve()
    output_root.mkdir(parents=True, exist_ok=True)
    env = _make_env(template_root)

    for src in _iter_files(template_root):
        rel = src.relative_to(template_root)
        # Render path components in case any directory name uses {{ … }}.
        rendered_parts = [_render_filename(env, p, context) for p in rel.parts]
        rel_rendered = Path(*rendered_parts)

        is_template = rel_rendered.suffix == RENDER_SUFFIX
        if is_template:
            rel_out = rel_rendered.with_suffix("")
        else:
            rel_out = rel_rendered

        dest = output_root / rel_out
        dest.parent.mkdir(parents=True, exist_ok=True)

        if is_template:
            # Use the env loader (relative-to-template_root) so includes /
            # extends would work if a future template needs them.
            template = env.get_template(str(rel).replace("\\", "/"))
            dest.write_text(template.render(**context), encoding="utf-8")
        else:
            shutil.copy2(src, dest)


def assert_no_unrendered_placeholders(root: Path) -> None:
    """Fail loudly if any rendered file still contains ``{{ ... }}``.

    The Jinja2 StrictUndefined check covers missing variables, but it
    cannot catch a stray ``{{ foo }}`` left in a file we *intentionally*
    didn't mark with ``.j2``. Run this after rendering to make that
    bug impossible to ship. Skips files we know contain literal
    Jinja2 / Django syntax (HTML templates, the Jinja2 README sample).
    """
    suspicious = []
    for path in _iter_files(root):
        if path.suffix in (".html",):
            # Django's template engine uses the same delimiters; a
            # Django ``{{ user.username }}`` is intentional.
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue  # binary asset, skip
        if "{{ " in text and " }}" in text:
            suspicious.append(path)
    if suspicious:
        joined = "\n  - ".join(str(p) for p in suspicious)
        raise RuntimeError(
            "Rendered tree still contains Jinja2-style placeholders in:\n  - "
            + joined
            + "\nFix the template (rename to .j2, or escape the literal braces)."
        )
