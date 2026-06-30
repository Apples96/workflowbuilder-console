# test(paradigm): accept 201 on file upload + dodge 429 throttling

**Issue:** [#26](https://gitlab.lighton.ai/paradigm/usescases/workflowbuilder/-/issues/26)
**Date:** 2026-05-15
**Status:** Proposed

## Problem

`tests/test_paradigm_api.py` asserts `response.status_code == 200` on Paradigm `POST /api/v2/files` uploads. The Paradigm v2 OpenAPI spec declares **`201 Created`** as the documented success response — the test contract is stale, the API behaviour is correct.

Additionally, the `uploaded_file_id` fixture is function-scoped, so 5 dependent tests across `TestParadigmFiles`, `TestParadigmChunks`, `TestParadigmDocumentSearch`, and `TestParadigmDocumentAnalysis` each trigger their own upload. Combined with the two standalone-upload tests, the same API key fires 7 uploads back-to-back in seconds, triggering `429 Too Many Requests` once the first couple succeed.

Discovered during the 2026-05-14 comprehensive test sweep (Agent B "Mode B" — 7 failures in `test_paradigm_api.py`). Raw evidence: `/tmp/agent_b/pytest.log`.

### Affected tests
- `TestParadigmFiles::test_file_upload`
- `TestParadigmFiles::test_file_wait_for_embedding`
- `TestParadigmFiles::test_file_get_status` (setup error via fixture)
- `TestParadigmFiles::test_file_ask_question` (setup error via fixture)
- `TestParadigmChunks::test_get_file_chunks` (setup error via fixture)
- `TestParadigmChunks::test_filter_chunks` (setup error via fixture)
- `TestParadigmChunks::test_query_chunks_raw` (setup error via fixture)

## Verification of API contract

The Paradigm v2 OpenAPI spec (`/openapi/api-reference/openapi-v2.yaml`, retrieved via `mcp__lighton-docs__query_docs_filesystem_light_on_documentation` on 2026-05-15) declares for `POST /api/v2/files`:

```yaml
responses:
  201:
    content:
      application/json:
        schema: { $ref: "#/components/schemas/FileCreateResponseSerializerV2" }
```

`200` is **not** a documented response for this endpoint. The test must accept `201`.

## Goals

1. Tests pass green against the current Paradigm API (or skip cleanly when `LIGHTON_API_KEY` is unset).
2. The patch is confined to `tests/test_paradigm_api.py`.
3. The throttle problem is fixed at the root (fewer redundant uploads), not just masked with `sleep`.
4. Strict assertions stay strict — only the upload status assertion is loosened, and only to `{200, 201}`.

## Non-goals

- Refactoring the rest of the Paradigm test suite.
- Changing the Paradigm client code under `api/` (no production code touched).
- Adding retry logic for non-upload endpoints (out of scope).
- Filing a backend ticket for the documented response: the spec already shows 201, so no separate ticket is needed.

## Design

### Approach

Introduce a single module-level helper that owns the upload contract (accepts `{200, 201}`, retries once on `429` honoring `Retry-After`), and convert the `uploaded_file_id` fixture from function scope to class scope. This combination eliminates 4 of the 7 redundant uploads outright and makes the remaining ones robust against transient throttling.

### Components

#### 1. `_upload_paradigm_file()` helper (new, module-level)

Centralises the upload contract so the three existing call sites converge on one definition.

```python
async def _upload_paradigm_file(client, headers_no_ct, filename, content,
                                 collection_type="private"):
    """POST a file to /api/v2/files, accept 200|201, retry once on 429.

    Centralises the upload contract: 201 is the documented response per
    the v2 OpenAPI spec, 200 is tolerated for backwards compatibility,
    and 429 (per-key throttle) gets one Retry-After-aware retry.

    Returns the parsed response JSON on success. Raises AssertionError
    with the full response body on any other status.
    """
    files = {"file": (filename, content, "text/plain")}
    data = {"collection_type": collection_type}
    for attempt in (1, 2):
        response = await client.post(
            f"{PARADIGM_BASE_URL}/api/v2/files",
            headers=headers_no_ct, files=files, data=data,
        )
        if response.status_code in (200, 201):
            return response.json()
        if response.status_code == 429 and attempt == 1:
            retry_after = float(response.headers.get("Retry-After", "5"))
            await asyncio.sleep(retry_after)
            continue
        raise AssertionError(
            f"Upload failed: {response.status_code} {response.text}"
        )
```

**Contract**
- **Input:** an open `httpx.AsyncClient`, the auth headers stripped of `Content-Type` (multipart sets its own), filename, bytes payload, optional `collection_type` (defaults to `"private"`).
- **Output:** the parsed JSON dict on success.
- **Failure modes:** raises `AssertionError` with the response status + body on:
  - any non-{200, 201, 429} status on the first attempt
  - any non-{200, 201} status on the second attempt (i.e., 429 persisted after backoff)
- **Side effects:** sleeps up to `Retry-After` seconds (default 5 s) on a single 429.

#### 2. `uploaded_file_id` fixture: scope change

Change from default function scope to **class scope** so a single upload is reused across every test method in the same `TestParadigm*` class.

```python
@pytest.fixture(scope="class", loop_scope="class")
async def uploaded_file_id(paradigm_headers):
    async with httpx.AsyncClient(timeout=60.0) as client:
        headers_no_ct = {k: v for k, v in paradigm_headers.items()
                         if k != "Content-Type"}
        test_content = b"Facture n 12345. Total TTC: 1200.00 EUR. ..."
        file_data = await _upload_paradigm_file(
            client, headers_no_ct, "test_facture.txt", test_content,
        )
        file_id = file_data["id"]

        # existing embedding-wait loop, unchanged
        for _ in range(30):
            await asyncio.sleep(2)
            status_response = await client.get(
                f"{PARADIGM_BASE_URL}/api/v2/files/{file_id}",
                headers=paradigm_headers,
            )
            if status_response.json().get("status") == "embedded":
                break

        yield file_id
```

**Upload-count effect**

| Class                        | Tests using fixture | Uploads (before) | Uploads (after) |
| ---------------------------- | ------------------- | ---------------- | --------------- |
| `TestParadigmDocumentSearch` | 2                   | 2                | 1               |
| `TestParadigmDocumentAnalysis` | 2                 | 2                | 1               |
| `TestParadigmFiles` (fixture users) | 2            | 2                | 1               |
| `TestParadigmChunks`         | 3                   | 3                | 1               |
| `TestParadigmFiles` standalone uploads | 2          | 2                | 2 (unchanged)   |
| **Total**                    |                     | **11**           | **6**           |

`pytest-asyncio` requires `loop_scope="class"` on class-scoped async fixtures so the event loop survives across the class's tests. This is the only `pytest-asyncio` configuration knob touched.

#### 3. Call-site replacements

Three locations call the upload endpoint directly today; all three switch to `_upload_paradigm_file()`:

- **Fixture body** (currently `tests/test_paradigm_api.py:30-50`): replaced as shown above. The downstream assertions on `file_data["id"]` etc. remain unchanged because the helper returns the same parsed JSON.
- **`test_file_upload`** (`tests/test_paradigm_api.py:213-239`): replace the manual `client.post` + `assert response.status_code == 200` with a call to the helper, then run the existing `id` / `filename` / `status` assertions on its return value.
- **`test_file_wait_for_embedding`** (`tests/test_paradigm_api.py:262-299`): replace the manual upload block with the helper, capture `file_id = result["id"]`, keep the embedding-wait loop verbatim.

### Data flow

```
test method
  └─ requests `uploaded_file_id` fixture
        └─ (class-scoped) calls _upload_paradigm_file
              └─ httpx POST /api/v2/files
                    ├─ 200|201 → return JSON
                    ├─ 429     → sleep(Retry-After) → retry once
                    └─ other   → raise AssertionError(body)
        └─ poll /api/v2/files/{id} until status="embedded"
        └─ yield file_id
  └─ assertions run against shared file_id
```

### Error-handling philosophy

Fail loudly, per project CLAUDE.md:
- Non-success statuses raise `AssertionError` with the full response body so debugging never requires a re-run.
- The 429 retry is bounded to a single attempt; a sustained throttle still surfaces as a test failure (correct signal — something is wrong upstream).
- No silent `except` clauses, no defaults that mask a failed upload.

## Verification

### Manual
```bash
cd tests
pytest test_paradigm_api.py -v -m paradigm
```
Expected: all `TestParadigmFiles` + `TestParadigmChunks` tests green, or `pytest.skip` with a clear reason when `LIGHTON_API_KEY` is unset.

A second back-to-back run must also stay green — this proves the throttle fix actually holds across reruns, not just on a cold key.

### CI
Existing `test-integration` GitLab CI job (which runs `pytest -m "not unit"`) picks up the change automatically. No CI configuration change required.

## Acceptance criteria

- [ ] **In-scope tests pass**: `test_file_upload`, `test_file_wait_for_embedding`, `test_file_get_status`, `test_get_file_chunks`, and `test_query_chunks_raw` go green on two consecutive live runs. (Or skip cleanly when `LIGHTON_API_KEY` is unset.)
- [ ] **Test-code diff** is confined to `tests/test_paradigm_api.py`. The design spec itself is documentation and lives under `docs/`.
- [ ] The only status-code assertion loosened in this patch is the upload response (`200` → `{200, 201}`). The `test_file_upload` filename equality is adapted to the documented `<stem>_<suffix>.<ext>` shape, not loosened to "anything".
- [ ] Two consecutive runs both pass with **zero 429s** — the throttle dodge holds across runs, not just on a cold key.
- [ ] Other failures in the same file (`test_file_ask_question` 405 wrong path; `test_filter_chunks` 400 payload schema drift; the `TestParadigmDocumentSearch`/`Analysis`/`ChatCompletions`/`Performance` cluster) are tracked separately in [#30](https://gitlab.lighton.ai/paradigm/usescases/workflowbuilder/-/issues/30) and are explicitly **not** in scope here.

## Alternatives considered

**A. Accept 200/201 + uniform 2 s sleep before every upload.** Smallest diff and exactly what the ticket sketches. Rejected because the hardcoded sleep is brittle (tightens or loosens with the per-key budget) and doesn't address the root cause — every dependent test still pays an upload.

**C. Retry helper only, keep fixture function-scoped.** Robust against 429 but still wasteful: every test that uses the fixture triggers another upload, and under heavy throttle each one pays a `Retry-After` backoff in serial. Rejected because halving upload count via class scope is a one-line change with no downside.

## Links

- Issue: [#26](https://gitlab.lighton.ai/paradigm/usescases/workflowbuilder/-/issues/26)
- Sweep report: `test-reports/FINAL.md` (P1.1)
- Raw failure log: `/tmp/agent_b/pytest.log`
- OpenAPI spec source: `/openapi/api-reference/openapi-v2.yaml` (via `mcp__lighton-docs` filesystem)
