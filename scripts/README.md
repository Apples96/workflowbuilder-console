# scripts/

Manual scripts for ad-hoc testing and API exploration. These are **not** pytest test
files and are intentionally excluded from the test suite.

"Env vars required" is what the **process being driven** needs. The
extraction/paradigm scripts run their own Anthropic / Paradigm calls
in-process, so the keys are theirs. The `run_*_e2e.py` drivers only talk
to a backend over HTTP — the keys must be set on the **backend's**
environment so its `/api/workflows-cell-based`, deploy, and execute
endpoints can call out.

| Script | Env vars required | Required by | Run from |
|---|---|---|---|
| `extraction_demo.py` | `ANTHROPIC_API_KEY` | the script (in-process Anthropic SDK) | project root (`api.*` imports) |
| `simple_paradigm_test.py` | `LIGHTON_API_KEY` | the script (in-process Paradigm client) | anywhere |
| `run_web_e2e.py` | `LIGHTON_API_KEY`, `ANTHROPIC_API_KEY` | the **backend** the script targets | project root, with the backend running on `--base-url` |
| `run_mcp_e2e.py` | `LIGHTON_API_KEY`, `ANTHROPIC_API_KEY` | the **backend** the script targets | project root, with the backend running on `--base-url` |

```bash
# from the repo root:
python scripts/extraction_demo.py

# from anywhere:
python scripts/simple_paradigm_test.py

# Real end-to-end smoke runs (slow — minutes per workflow, real LLM + Paradigm calls).
# Pytest coverage of the deploy HTTP contract lives in tests/eval/test_{web,mcp}_integration.py;
# these scripts remain for manual full-pipeline verification.
python scripts/run_web_e2e.py --workflow-file tests/e2e-workflows/test-single-doc-extraction.md
python scripts/run_mcp_e2e.py --workflow-file tests/e2e-workflows/test-single-doc-extraction.md
```
