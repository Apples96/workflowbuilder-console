"""Report shape + incremental save for the QA roundtrip driver.

Distinct from ``tests/eval/reporter.py`` because the QA report nests
multiple roundtrips per test, not just a single execution.
"""

import json
import os
import time
from typing import Any, Dict, List, Optional


def make_roundtrip_entry(
    name: str,
    status: str,
    time_seconds: float,
    error: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """One roundtrip's row in the per-test result."""
    return {
        "roundtrip": name,
        "status": status,  # "passed" | "failed" | "skipped" | "error"
        "time_seconds": round(time_seconds, 1),
        "error": error,
        "details": details or {},
    }


def make_test_entry(name: str, tags: List[str]) -> Dict[str, Any]:
    """Skeleton for one workflow's row. Roundtrips appended as they finish."""
    return {
        "name": name,
        "tags": tags,
        "roundtrips": [],
        "status": "pending",  # rolled up after all roundtrips complete
        "time_seconds": 0.0,
    }


def roll_up_status(test: Dict[str, Any]) -> None:
    """Set ``test['status']`` from the union of roundtrip statuses.

    Any failed/error roundtrip fails the whole test. ``skipped`` does not.
    """
    statuses = [r["status"] for r in test["roundtrips"]]
    test["time_seconds"] = round(sum(r["time_seconds"] for r in test["roundtrips"]), 1)
    if not statuses:
        test["status"] = "pending"
    elif any(s == "error" for s in statuses):
        test["status"] = "error"
    elif any(s == "failed" for s in statuses):
        test["status"] = "failed"
    elif all(s in ("passed", "skipped") for s in statuses):
        test["status"] = "passed"
    else:
        test["status"] = "failed"


def build_summary(tests: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregate counts for the report header."""
    total = len(tests)
    passed = sum(1 for t in tests if t["status"] == "passed")
    failed = sum(1 for t in tests if t["status"] == "failed")
    errored = sum(1 for t in tests if t["status"] == "error")
    total_time = sum(t["time_seconds"] for t in tests)
    return {
        "total": total,
        "passed": passed,
        "failed": failed,
        "errored": errored,
        "total_time_seconds": round(total_time, 1),
        "pass_rate": (passed / total) if total else 0.0,
    }


def write_incremental_report(report_path: str, report: Dict[str, Any]) -> None:
    """Persist the report after every scenario so SIGINT keeps partial data.

    Writes atomically (tmp file + rename) so a crash mid-write does not
    leave a half-written JSON behind.
    """
    report["summary"] = build_summary(report["tests"])
    report["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    tmp = report_path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(report, f, indent=2, default=str)
    os.replace(tmp, report_path)


def new_report() -> Dict[str, Any]:
    return {
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "updated_at": None,
        "tests": [],
        "summary": build_summary([]),
    }
