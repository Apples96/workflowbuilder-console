## User-reported issue

Hitting an error after I click run on a 2-cell workflow.

---

<details><summary>Environment</summary>

- **App version**: `abc1234`
- **URL**: `https://example.com/`
- **User-agent**: `Mozilla/5.0`
- **Viewport**: `1440x900`
- **Reported at (UTC)**: `2026-05-14T12:00:02Z`

</details>

<details><summary>Workflow state</summary>

- **Workflow ID**: `wf-42`
- **Description**: Read doc, extract field, validate
- **Status**: `failed`

### Plan

```json
{
  "shared_context_schema": {
    "field_a": "str"
  },
  "cell_count": 2
}
```

### Cell statuses

| # | Cell ID | Status | Time (s) | Error? |
|---|---|---|---|---|
| 1 | `c1` | completed | 2.1 | - |
| 2 | `c2` | failed | 0.5 | yes |

### Failed cell details

#### Cell `c2`

```
ValueError: invalid field_a
```

</details>

<details><summary>Browser console errors (last 1)</summary>

```
[2026-05-14T12:00:00Z] TypeError: x is undefined
  at foo (idx:42)
```

</details>

<details><summary>Network failures (last 1)</summary>

| Time | Method | URL | Status | Response excerpt |
|---|---|---|---|---|
| 2026-05-14T12:00:01Z | POST | `/api/workflows/wf-42/execute-stream` | 500 | Internal Server Error |

</details>


---
_Filed via in-app bug reporter. Reporter anonymous. Commit: `abc1234`._
