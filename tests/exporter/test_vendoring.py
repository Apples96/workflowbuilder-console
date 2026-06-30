"""Unit tests for the paradigm_client import rewrite.

The rewrite is a single regex (`api/exporter/vendoring.py`) but a
broken substitution would break every deployed app — so we cover the
expected and a few adversarial shapes the combiner could plausibly
emit.
"""

import textwrap

from api.exporter.vendoring import rewrite_paradigm_import


def test_top_level_import_is_rewritten():
    src = "from paradigm_client import ParadigmClient\n"
    assert rewrite_paradigm_import(src) == "from .paradigm_client import ParadigmClient\n"


def test_relative_import_is_left_alone():
    """Idempotent: re-running the rewrite on already-rewritten code is a no-op."""
    src = "from .paradigm_client import ParadigmClient\n"
    assert rewrite_paradigm_import(src) == src


def test_indented_import_inside_function_is_rewritten_with_indent_preserved():
    """Cell code may import inside an async function — preserve indentation."""
    src = textwrap.dedent(
        """
        async def execute_cell(context):
            from paradigm_client import ParadigmClient
            client = ParadigmClient()
        """
    )
    rewritten = rewrite_paradigm_import(src)
    assert "    from .paradigm_client import ParadigmClient" in rewritten


def test_unrelated_imports_are_untouched():
    src = "from typing import Dict\nfrom paradigm_client import ParadigmClient\nimport asyncio\n"
    rewritten = rewrite_paradigm_import(src)
    assert "from typing import Dict" in rewritten
    assert "import asyncio" in rewritten
    assert "from .paradigm_client import ParadigmClient" in rewritten


def test_does_not_match_substring_in_other_module():
    """A module called e.g. ``my_paradigm_client`` should be untouched."""
    src = "from my_paradigm_client import Foo\n"
    assert rewrite_paradigm_import(src) == src


def test_string_literal_mentioning_paradigm_client_is_left_alone():
    """The pattern is anchored to line start; quoted text in a docstring or
    string literal must survive intact."""
    src = '"""Use `from paradigm_client import ParadigmClient` in the runner."""\n'
    assert rewrite_paradigm_import(src) == src


def test_bare_import_is_rewritten():
    """``import paradigm_client`` -> ``from . import paradigm_client``."""
    src = "import paradigm_client\n"
    assert rewrite_paradigm_import(src) == "from . import paradigm_client\n"


def test_aliased_import_preserves_alias():
    """``import paradigm_client as pc`` -> ``from . import paradigm_client as pc``."""
    src = "import paradigm_client as pc\n"
    assert rewrite_paradigm_import(src) == "from . import paradigm_client as pc\n"


def test_bare_import_does_not_match_substring():
    """``import my_paradigm_client`` must be left alone."""
    src = "import my_paradigm_client\n"
    assert rewrite_paradigm_import(src) == src


def test_indented_bare_import_is_rewritten_with_indent_preserved():
    src = "    import paradigm_client as pc\n"
    assert rewrite_paradigm_import(src) == "    from . import paradigm_client as pc\n"


def test_idempotent_on_already_rewritten_bare_import():
    src = "from . import paradigm_client as pc\n"
    assert rewrite_paradigm_import(src) == src


def test_mixed_shapes_are_all_rewritten():
    src = (
        "from paradigm_client import ParadigmClient\n"
        "import paradigm_client\n"
        "import paradigm_client as pc\n"
    )
    rewritten = rewrite_paradigm_import(src)
    assert "from .paradigm_client import ParadigmClient" in rewritten
    assert "from . import paradigm_client\n" in rewritten
    assert "from . import paradigm_client as pc\n" in rewritten
