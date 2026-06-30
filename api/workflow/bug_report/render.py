"""Render an LLM-friendly markdown issue body for a bug report.

Layout: verbatim user description, then a sequence of collapsible <details>
blocks (Environment / Workflow state / Console errors / Network failures).
Empty sections are omitted to avoid noise."""

import json
from typing import Any, Dict, Optional

from api.models import BugReportRequest

_TITLE_MAX = 70


def render_issue_title(req: BugReportRequest) -> str:
    """Title = ``[Bug] <user_title or first-line-of-description>`` truncated."""
    raw = (req.title or "").strip()
    if not raw:
        first_line = req.description.strip().splitlines()[0]
        raw = first_line.strip()
    if len(raw) > _TITLE_MAX:
        raw = raw[: _TITLE_MAX - 1].rstrip() + "…"
    return f"[Bug] {raw}"


def render_issue_body(req: BugReportRequest, snapshot: Optional[Dict[str, Any]]) -> str:
    """Build the GitLab issue markdown body."""
    parts: list[str] = []
    parts.append("## User-reported issue\n")
    parts.append(req.description.strip())
    parts.append("\n---\n")

    parts.append(_render_env(req))

    if snapshot is not None:
        parts.append(_render_workflow(snapshot))

    if req.console_errors:
        parts.append(_render_console_errors(req))

    if req.network_failures:
        parts.append(_render_network_failures(req))

    parts.append(
        f"\n---\n_Filed via in-app bug reporter. "
        f"Reporter anonymous. Commit: `{req.env.app_version}`._\n"
    )
    return "\n".join(parts)


def _render_env(req: BugReportRequest) -> str:
    e = req.env
    return (
        "<details><summary>Environment</summary>\n\n"
        f"- **App version**: `{e.app_version}`\n"
        f"- **URL**: `{e.url}`\n"
        f"- **User-agent**: `{e.user_agent}`\n"
        f"- **Viewport**: `{e.viewport}`\n"
        f"- **Reported at (UTC)**: `{e.timestamp_iso}`\n"
        "\n</details>\n"
    )


def _render_workflow(snap: Dict[str, Any]) -> str:
    cells = snap.get("cells", [])
    table_rows = (
        "\n".join(
            f"| {c['step_number']} | `{c['id']}` | {c['status']} "
            f"| {c.get('execution_time') or '-'} "
            f"| {'yes' if c.get('error') else '-'} |"
            for c in cells
        )
        or "| – | – | – | – | – |"
    )

    failed_blocks = []
    for c in cells:
        if c.get("error"):
            failed_blocks.append(f"#### Cell `{c['id']}`\n\n```\n{c['error']}\n```\n")
    failed_section = (
        "\n### Failed cell details\n\n" + "\n".join(failed_blocks)
        if failed_blocks
        else ""
    )

    plan_payload = {
        "shared_context_schema": snap.get("shared_context_schema", {}),
        "cell_count": len(cells),
    }

    return (
        "<details><summary>Workflow state</summary>\n\n"
        f"- **Workflow ID**: `{snap.get('id')}`\n"
        f"- **Description**: {snap.get('description')}\n"
        f"- **Status**: `{snap.get('status')}`\n\n"
        "### Plan\n\n```json\n"
        f"{json.dumps(plan_payload, indent=2, ensure_ascii=False)}\n"
        "```\n\n"
        "### Cell statuses\n\n"
        "| # | Cell ID | Status | Time (s) | Error? |\n"
        "|---|---|---|---|---|\n"
        f"{table_rows}\n"
        f"{failed_section}"
        "\n</details>\n"
    )


def _render_console_errors(req: BugReportRequest) -> str:
    lines = "\n".join(
        f"[{ce.ts}] {ce.message}" + (f"\n  {ce.stack}" if ce.stack else "")
        for ce in req.console_errors
    )
    return (
        f"<details><summary>Browser console errors (last {len(req.console_errors)})</summary>\n\n"
        f"```\n{lines}\n```\n"
        "\n</details>\n"
    )


def _render_network_failures(req: BugReportRequest) -> str:
    rows = "\n".join(
        f"| {nf.ts} | {nf.method} | `{nf.url}` | {nf.status} | "
        f"{nf.response_excerpt[:200].replace(chr(10), ' ')} |"
        for nf in req.network_failures
    )
    return (
        f"<details><summary>Network failures (last {len(req.network_failures)})</summary>\n\n"
        "| Time | Method | URL | Status | Response excerpt |\n"
        "|---|---|---|---|---|\n"
        f"{rows}\n"
        "\n</details>\n"
    )
