"""Smoke test for the standalone Paradigm client.

The file is shipped verbatim into every downloadable workflow ZIP. A syntax
error or top-level import failure here means every download is broken — and
nothing else in the suite parses this file. One trivial test catches that.
"""

import importlib

import pytest

pytestmark = pytest.mark.unit


def test_paradigm_client_standalone_imports_and_exposes_class():
    module = importlib.import_module("api.paradigm_client_standalone")
    assert hasattr(module, "ParadigmClient"), (
        "paradigm_client_standalone must export ParadigmClient — every shipped "
        "ZIP imports it by name."
    )
