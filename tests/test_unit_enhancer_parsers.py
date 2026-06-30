"""Unit tests for the enhancer's pure regex parsers.

``WorkflowEnhancer._extract_questions_and_warnings`` and
``_parse_parallelization_info`` are pure functions over LLM output. They drive
the user-facing "AMBIGUITY DETECTED" warnings and the planner's parallelization
hints, so silent breakage here changes the UX (or, worse, hides ambiguity).

Tests use the methods directly without instantiating the Anthropic client,
since neither parser touches the network. We bypass ``__init__`` to keep the
test offline and deterministic.
"""

import textwrap

import pytest

from api.workflow.core.enhancer import WorkflowEnhancer

pytestmark = pytest.mark.unit


def _enhancer() -> WorkflowEnhancer:
    """Build an enhancer without hitting the Anthropic client constructor."""
    return WorkflowEnhancer.__new__(WorkflowEnhancer)


# ---------------------------------------------------------------------------
# _extract_questions_and_warnings
# ---------------------------------------------------------------------------

def test_extract_numbered_questions_in_english():
    text = textwrap.dedent("""
        STEP 1: Do thing one.

        QUESTIONS AND LIMITATIONS:
        1. Where should output go?
        2. Should files be renamed?

        STEP 2: Do thing two.
    """).strip()
    out = _enhancer()._extract_questions_and_warnings(text)
    assert out["questions"] == [
        "Where should output go?",
        "Should files be renamed?",
    ]
    assert out["warnings"] == []


def test_extract_numbered_questions_in_french():
    """The regex accepts the FR header form ``QUESTIONS ET LIMITATIONS:``."""
    text = textwrap.dedent("""
        ÉTAPE 1: Faire la chose une.

        QUESTIONS ET LIMITATIONS:
        1. Où mettre le résultat ?
        2. Renommer les fichiers ?

        ÉTAPE 2: Faire la chose deux.
    """).strip()
    out = _enhancer()._extract_questions_and_warnings(text)
    assert "Où mettre le résultat ?" in out["questions"]
    assert "Renommer les fichiers ?" in out["questions"]


def test_extract_classifies_ambiguity_as_warning_not_question():
    """``AMBIGUITY DETECTED`` blocks are warnings, not numbered questions."""
    text = textwrap.dedent("""
        STEP 1: Search.

        QUESTIONS AND LIMITATIONS:
        AMBIGUITY DETECTED: the term "report" could mean a PDF or a JSON dump.
    """).strip()
    out = _enhancer()._extract_questions_and_warnings(text)
    assert out["questions"] == []
    assert len(out["warnings"]) == 1
    assert "AMBIGUITY DETECTED" in out["warnings"][0]


def test_extract_classifies_warning_emoji_as_warning():
    """A leading ⚠️ is the other warning marker the enhancer prompt emits."""
    text = textwrap.dedent("""
        QUESTIONS AND LIMITATIONS:
        ⚠️ The data.gouv.fr endpoint may rate-limit on parallel requests.
    """).strip()
    out = _enhancer()._extract_questions_and_warnings(text)
    assert out["questions"] == []
    assert len(out["warnings"]) == 1


def test_extract_skips_explicit_none_values():
    """Both ``None.`` (EN) and ``Aucune.`` (FR) are sentinel values meaning
    'no questions' and must NOT become a question entry."""
    for sentinel in ("None.", "None", "Aucune.", "AUCUNE"):
        text = "QUESTIONS AND LIMITATIONS:\n{}\n\nSTEP 1: x".format(sentinel)
        out = _enhancer()._extract_questions_and_warnings(text)
        assert out["questions"] == [], "sentinel {!r} produced questions".format(sentinel)
        assert out["warnings"] == [], "sentinel {!r} produced warnings".format(sentinel)


def test_extract_returns_empty_lists_when_section_missing():
    text = "STEP 1: just a step\n\nSTEP 2: another step"
    out = _enhancer()._extract_questions_and_warnings(text)
    assert out == {"questions": [], "warnings": []}


def test_extract_handles_unnumbered_prose_as_single_question():
    """If the section content is free-text rather than a numbered list, the
    parser still surfaces it as one question entry — better than dropping
    user-relevant ambiguity."""
    text = textwrap.dedent("""
        QUESTIONS AND LIMITATIONS:
        Should the output use the same currency as the input documents?
    """).strip()
    out = _enhancer()._extract_questions_and_warnings(text)
    assert len(out["questions"]) == 1
    assert "currency" in out["questions"][0]


# ---------------------------------------------------------------------------
# _parse_parallelization_info
# ---------------------------------------------------------------------------

def test_parallelization_info_no_layers_yields_defaults():
    info = _enhancer()._parse_parallelization_info("STEP 1: alpha\nSTEP 2: beta")
    assert info["total_layers"] == 1
    assert info["parallel_layers"] == 0
    assert info["parallel_steps_count"] == 0
    assert info["has_parallelization"] is False


def test_parallelization_info_counts_layers_and_parallel_layers():
    text = textwrap.dedent("""
        LAYER 1: setup
        STEP 1: do A

        LAYER 2 (PARALLEL): extractions
        STEP 2.1: extract X
        STEP 2.2: extract Y
        STEP 2.3: extract Z

        LAYER 3: combine
        STEP 3: aggregate
    """).strip()
    info = _enhancer()._parse_parallelization_info(text)
    assert info["total_layers"] == 3
    assert info["parallel_layers"] == 1
    # 2.1 / 2.2 / 2.3 are three parallel steps in one layer.
    assert info["parallel_steps_count"] == 3
    assert info["has_parallelization"] is True


def test_parallelization_info_summary_block_overrides_inferred_counts():
    """If the LLM emits a ``PARALLELIZATION SUMMARY`` block, its declared
    counts are authoritative — they override what was inferred from the
    layer headers above."""
    text = textwrap.dedent("""
        LAYER 1: solo
        STEP 1: do thing

        PARALLELIZATION SUMMARY:
        TOTAL LAYERS: 5
        PARALLEL LAYERS: 2
    """).strip()
    info = _enhancer()._parse_parallelization_info(text)
    assert info["total_layers"] == 5
    assert info["parallel_layers"] == 2


def test_parallelization_info_is_case_insensitive_for_layer_headers():
    text = "layer 1: alpha\nLayer 2 (parallel): beta\nstep 2.1: x\nstep 2.2: y"
    info = _enhancer()._parse_parallelization_info(text)
    assert info["total_layers"] == 2
    assert info["parallel_layers"] == 1


def test_parallelization_info_does_not_crash_on_malformed_input():
    """Anything in: the parser must never throw — it logs and returns
    defaults so a malformed enhancer response doesn't break the whole flow."""
    info = _enhancer()._parse_parallelization_info("LAYER NOT_A_NUMBER: weird")
    assert info["total_layers"] == 1
    assert info["parallel_layers"] == 0
