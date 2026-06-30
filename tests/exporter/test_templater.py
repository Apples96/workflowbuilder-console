"""Unit tests for the Jinja2 directory walker.

Covers the three things that would silently produce a broken tarball:

  - StrictUndefined catches a typoed variable instead of writing ``""``.
  - ``.j2`` files are rendered AND have the suffix stripped.
  - Non-``.j2`` files are copied verbatim.
"""

from pathlib import Path

import pytest

from api.exporter.templater import (
    assert_no_unrendered_placeholders,
    render_template_tree,
)


def _seed_template(root: Path) -> None:
    """Write a small template tree the test owns end to end."""
    (root / "main").mkdir(parents=True)
    (root / "main" / "settings.py.j2").write_text(
        "WORKFLOW = '{{ workflow_name }}'\nSLUG = '{{ workflow_slug }}'\n"
    )
    (root / "verbatim.txt").write_text("static content\n")
    (root / "list.txt.j2").write_text(
        "slots:\n{% for s in expected_input_files %}- {{ s.slot_name }}\n{% endfor %}"
    )


def test_renders_j2_files_and_strips_suffix(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    _seed_template(src)
    out = tmp_path / "out"

    render_template_tree(
        src,
        out,
        {
            "workflow_name": "My Cool Flow",
            "workflow_slug": "my-cool-flow",
            "expected_input_files": [{"slot_name": "alpha"}, {"slot_name": "beta"}],
        },
    )

    assert (out / "main" / "settings.py").read_text() == (
        "WORKFLOW = 'My Cool Flow'\nSLUG = 'my-cool-flow'\n"
    )
    # The .j2 suffix MUST be stripped — the deployed app needs settings.py,
    # not settings.py.j2.
    assert not (out / "main" / "settings.py.j2").exists()


def test_non_j2_files_are_copied_verbatim(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    _seed_template(src)
    out = tmp_path / "out"

    render_template_tree(
        src,
        out,
        {
            "workflow_name": "n",
            "workflow_slug": "n",
            "expected_input_files": [],
        },
    )

    # Verbatim copy preserves content byte-for-byte.
    assert (out / "verbatim.txt").read_text() == "static content\n"


def test_loop_renders_each_slot(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    _seed_template(src)
    out = tmp_path / "out"

    render_template_tree(
        src,
        out,
        {
            "workflow_name": "x",
            "workflow_slug": "x",
            "expected_input_files": [
                {"slot_name": "alpha"},
                {"slot_name": "beta"},
            ],
        },
    )

    rendered = (out / "list.txt").read_text()
    assert "- alpha" in rendered
    assert "- beta" in rendered


def test_missing_variable_raises_loudly(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "ref.j2").write_text("hello {{ missing_key }}\n")
    out = tmp_path / "out"

    # StrictUndefined turns a missing variable into a hard error at
    # export time — before we ship a half-rendered tarball.
    with pytest.raises(Exception):
        render_template_tree(src, out, {})


def test_assert_no_unrendered_placeholders_passes_clean_tree(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    (out / "ok.py").write_text("x = 1\n")
    # No exception — the assertion is only about double-curly leakage.
    assert_no_unrendered_placeholders(out)


def test_assert_no_unrendered_placeholders_flags_leakage(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    (out / "bad.py").write_text("x = '{{ leaked }}'\n")
    with pytest.raises(RuntimeError, match="placeholders"):
        assert_no_unrendered_placeholders(out)


def test_assert_ignores_html_django_templates(tmp_path: Path) -> None:
    """``.html`` templates legitimately contain Django ``{{ }}`` syntax."""
    out = tmp_path / "out"
    out.mkdir()
    (out / "page.html").write_text("<p>{{ user.username }}</p>\n")
    assert_no_unrendered_placeholders(out)
