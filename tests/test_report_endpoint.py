"""Why: the report endpoint is the only path the builder UI calls; its
success/failure paths and shape changes break the dropdown directly."""

from io import BytesIO
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient

from api.main import app

pytestmark = pytest.mark.unit


@pytest.fixture
def client():
    return TestClient(app)


def _example(example_id: str = "ex-1") -> dict:
    return {
        "example_id": example_id,
        "query": "Test query",
        "cells": [
            {
                "index": 1,
                "name": "do_thing",
                "status": "completed",
                "input_variables": {"user_input": "x"},
                "output_variables": {"result": "ok"},
            }
        ],
        "final_output_variables": {"result": "ok"},
    }


def _body(fmt: str, examples: list[dict]) -> dict:
    return {
        "format": fmt,
        "workflow_name": "Smoke",
        "workflow_description": "",
        "examples": examples,
    }


def test_pdf_single_example_returns_pdf_bytes(client):
    """Why: single example must NOT zip — clients download as .pdf."""
    r = client.post("/api/workflows/wf-test/report", json=_body("pdf", [_example()]))
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/pdf"
    assert r.content[:5] == b"%PDF-"
    assert "filename=" in r.headers["content-disposition"]


def test_docx_single_example_returns_docx_bytes(client):
    """Why: DOCX MIME type must be set so browsers/Word recognise the file."""
    r = client.post("/api/workflows/wf-test/report", json=_body("docx", [_example()]))
    assert r.status_code == 200
    assert "officedocument.wordprocessingml" in r.headers["content-type"]


def test_multiple_examples_returns_zip(client):
    """Why: N examples bundle into a single zip download — one click, all
    reports."""
    r = client.post(
        "/api/workflows/wf-test/report",
        json=_body("pdf", [_example("a"), _example("b")]),
    )
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/zip"
    with ZipFile(BytesIO(r.content)) as z:
        assert len(z.namelist()) == 2


def test_unknown_format_returns_400(client):
    """Why: unknown formats must fail loud at the API boundary."""
    r = client.post("/api/workflows/wf-test/report", json=_body("html", [_example()]))
    assert r.status_code in (400, 422)


def test_empty_examples_returns_400(client):
    """Why: empty payload is a client bug — must be rejected, not silently
    return an empty zip."""
    r = client.post("/api/workflows/wf-test/report", json=_body("pdf", []))
    assert r.status_code in (400, 422)
