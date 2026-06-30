#!/usr/bin/env python3
"""QA roundtrip driver for the workflow builder.

Runs the matrix: workflows × roundtrips. Each roundtrip is independent
and self-contained (baseline → hydrate → deploy-web → docker). Results
are written incrementally to ``tests/qa/reports/qa-<timestamp>.json`` so
a SIGINT mid-run preserves whatever finished.

Usage:
    python tests/qa/qa_roundtrip.py                          # all tests, all roundtrips except docker
    python tests/qa/qa_roundtrip.py --enable-docker          # include the docker leg
    python tests/qa/qa_roundtrip.py --filter single-doc      # filter by name
    python tests/qa/qa_roundtrip.py --tags extraction        # filter by tags (AND)
    python tests/qa/qa_roundtrip.py --roundtrips baseline,hydrate
    python tests/qa/qa_roundtrip.py --keep-artifacts         # skip docker teardown / tmp cleanup
"""

import argparse
import asyncio
import logging
import os
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional

import httpx
import yaml
from dotenv import load_dotenv

PROJECT_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)
sys.path.insert(0, PROJECT_ROOT)

load_dotenv(os.path.join(PROJECT_ROOT, ".env"))

from tests.eval.runner import extract_workflow_description  # noqa: E402
from tests.qa.roundtrips.baseline import run_baseline  # noqa: E402
from tests.qa.roundtrips.deploy_web import run_deploy_web  # noqa: E402
from tests.qa.roundtrips.docker import run_docker  # noqa: E402
from tests.qa.roundtrips.hydrate import run_hydrate  # noqa: E402
from tests.qa.roundtrips.report import (  # noqa: E402
    make_test_entry,
    new_report,
    roll_up_status,
    write_incremental_report,
)

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s"
)
logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "http://localhost:8000/api"
DEFAULT_ROUNDTRIPS = ["baseline", "hydrate", "deploy-web", "docker"]
QA_DIR = os.path.dirname(os.path.abspath(__file__))
REPORTS_DIR = os.path.join(QA_DIR, "reports")
MANIFEST_PATH = os.path.join(PROJECT_ROOT, "tests", "eval", "manifest.yaml")


def _load_manifest() -> Dict[str, Any]:
    with open(MANIFEST_PATH, "r") as f:
        return yaml.safe_load(f)


def _filter_tests(
    tests: List[Dict[str, Any]],
    filter_name: Optional[str],
    filter_tags: Optional[List[str]],
) -> List[Dict[str, Any]]:
    if filter_name:
        tests = [t for t in tests if filter_name.lower() in t["name"].lower()]
    if filter_tags:
        tests = [
            t for t in tests if all(tag in t.get("tags", []) for tag in filter_tags)
        ]
    return tests


def _roundtrips_for(test_config: Dict[str, Any], requested: List[str]) -> List[str]:
    """Intersect the test's declared ``roundtrips`` with the CLI request.

    A test without an explicit ``roundtrips`` field defaults to baseline only
    (so adding new tests to the manifest doesn't accidentally pull them into
    the heavy matrix). The CLI selection is always a hard filter.
    """
    declared = test_config.get("roundtrips") or ["baseline"]
    return [r for r in declared if r in requested]


def _preflight(enable_docker: bool, base_url: str) -> Optional[str]:
    """Hard-fail before any test runs. Returns None on success, error string on failure."""
    missing = [
        k for k in ("LIGHTON_API_KEY", "ANTHROPIC_API_KEY") if not os.environ.get(k)
    ]
    if missing:
        return "Required env vars not set: {}. Add them to .env at repo root.".format(
            ", ".join(missing)
        )

    try:
        with httpx.Client(timeout=5.0) as c:
            r = c.get("{}/version".format(base_url))
            if r.status_code != 200:
                return "Backend at {} returned HTTP {} on /version".format(
                    base_url, r.status_code
                )
    except Exception as e:
        return "Backend at {} not reachable: {}".format(base_url, e)

    if enable_docker:
        try:
            proc = subprocess.run(
                ["docker", "compose", "version"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if proc.returncode != 0:
                return "docker compose unavailable: {}".format(proc.stderr[:200])
        except FileNotFoundError:
            return "docker CLI not found on PATH"
        except subprocess.TimeoutExpired:
            return "docker compose version timed out"
        # Daemon liveness: `compose version` is a pure-client check and
        # passes even when Docker Desktop is stopped. `docker info` is the
        # cheapest call that actually round-trips through the daemon.
        try:
            info = subprocess.run(
                ["docker", "info", "--format", "{{.ServerVersion}}"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if info.returncode != 0 or not info.stdout.strip():
                return (
                    "docker daemon unreachable. Start Docker Desktop and retry. "
                    "stderr={}".format(info.stderr[-200:])
                )
        except subprocess.TimeoutExpired:
            return "docker info timed out — daemon likely stopped"

    return None


async def _run_one_test(
    client: httpx.AsyncClient,
    base_url: str,
    test_config: Dict[str, Any],
    roundtrips: List[str],
    keep_artifacts: bool,
) -> Dict[str, Any]:
    """Run every selected roundtrip for one workflow sequentially.

    Each roundtrip's result populates ``test_entry['roundtrips']``. State
    flows down: baseline → hydrate/deploy-web/docker. If baseline fails or
    errors, downstream roundtrips run but most will short-circuit to
    "skipped" because they have no workflow_id to operate on.
    """
    name = test_config["name"]
    tags = test_config.get("tags", [])
    test_entry = make_test_entry(name, tags)

    baseline_workflow_id: Optional[str] = None
    baseline_plan: Optional[Dict[str, Any]] = None
    baseline_file_ids: List[int] = []
    user_input = test_config.get("user_input", "Execute workflow")
    description = extract_workflow_description(test_config["workflow_file"])
    doc_paths_used: List[str] = []
    saved_workflow_id: Optional[str] = None

    if "baseline" in roundtrips:
        logger.info("=== %s :: baseline ===", name)
        entry, workflow_id, plan, file_ids, user_input = await run_baseline(
            client, base_url, test_config
        )
        test_entry["roundtrips"].append(entry)
        baseline_workflow_id = workflow_id
        baseline_plan = plan
        baseline_file_ids = file_ids
        # The runner extracts doc paths inside run_baseline; redo here too so
        # downstream roundtrips can replay the same files without re-importing
        # private helpers. Keeps the contract between modules thin.
        from tests.eval.runner import extract_document_paths

        doc_paths_used = test_config.get("documents", []) or extract_document_paths(
            test_config["workflow_file"]
        )

    if "hydrate" in roundtrips:
        logger.info("=== %s :: hydrate ===", name)
        entry, saved_id, _hydrated_id = await run_hydrate(
            client,
            base_url,
            test_config,
            baseline_workflow_id,
            baseline_plan,
            baseline_file_ids,
            description,
        )
        test_entry["roundtrips"].append(entry)
        saved_workflow_id = saved_id

    if "deploy-web" in roundtrips:
        logger.info("=== %s :: deploy-web ===", name)
        entry, _url = await run_deploy_web(
            client,
            base_url,
            test_config,
            baseline_workflow_id,
            doc_paths_used,
            user_input,
        )
        test_entry["roundtrips"].append(entry)

    if "docker" in roundtrips:
        logger.info("=== %s :: docker ===", name)
        # If hydrate didn't run we still need a saved_workflow_id; rediscover
        # by listing the saved store (autosave from baseline created the row).
        if saved_workflow_id is None and baseline_workflow_id is not None:
            try:
                resp = await client.get(
                    "{}/saved-workflows".format(base_url),
                    params={"limit": 20},
                    timeout=30.0,
                )
                resp.raise_for_status()
                rows = resp.json()
                if rows:
                    saved_workflow_id = rows[0]["id"]
            except Exception as e:
                logger.warning(
                    "[docker:%s] could not discover saved_workflow_id: %s", name, e
                )

        entry = await run_docker(
            client,
            base_url,
            test_config,
            saved_workflow_id,
            doc_paths_used,
            user_input,
            keep_artifacts=keep_artifacts,
        )
        test_entry["roundtrips"].append(entry)

    roll_up_status(test_entry)
    return test_entry


async def _drive(
    base_url: str,
    tests: List[Dict[str, Any]],
    roundtrips: List[str],
    report_path: str,
    keep_artifacts: bool,
) -> Dict[str, Any]:
    report = new_report()
    # Autosave MUST be enabled for the hydrate / docker roundtrips to find
    # a saved row. So no X-Disable-Autosave header here, unlike the eval runner.
    async with httpx.AsyncClient() as client:
        for tc in tests:
            selected = _roundtrips_for(tc, roundtrips)
            if not selected:
                logger.info("Skipping %s (no roundtrips selected for it)", tc["name"])
                continue
            t0 = time.time()
            try:
                entry = await _run_one_test(
                    client, base_url, tc, selected, keep_artifacts
                )
            except Exception as e:
                logger.exception("[%s] driver crashed: %s", tc["name"], e)
                entry = make_test_entry(tc["name"], tc.get("tags", []))
                entry["status"] = "error"
                entry["error"] = str(e)
            entry.setdefault("time_seconds", round(time.time() - t0, 1))
            report["tests"].append(entry)
            write_incremental_report(report_path, report)
            logger.info(
                "[%s] %s (%.0fs)",
                entry["status"].upper(),
                tc["name"],
                entry["time_seconds"],
            )
    return report


def _print_summary(report: Dict[str, Any]) -> None:
    s = report["summary"]
    print("\n=== QA Roundtrip Summary ===")
    print(
        "Total: {}  Passed: {}  Failed: {}  Errored: {}  Time: {:.0f}s  Pass rate: {:.0%}".format(
            s["total"],
            s["passed"],
            s["failed"],
            s["errored"],
            s["total_time_seconds"],
            s["pass_rate"],
        )
    )
    for t in report["tests"]:
        line = "  [{}] {} ({:.0f}s)".format(
            t["status"].upper(), t["name"], t["time_seconds"]
        )
        print(line)
        for r in t["roundtrips"]:
            icon = {
                "passed": "PASS",
                "failed": "FAIL",
                "error": "ERR",
                "skipped": "SKIP",
            }.get(r["status"], "?")
            sub = "       [{}] {} ({:.0f}s)".format(
                icon, r["roundtrip"], r["time_seconds"]
            )
            if r.get("error"):
                sub += " — {}".format((r["error"] or "")[:160])
            print(sub)
    print()


def main():
    parser = argparse.ArgumentParser(
        description="QA roundtrip driver for the workflow builder"
    )
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--filter", dest="filter_name")
    parser.add_argument(
        "--tags", help="Comma-separated; tests must have ALL listed tags"
    )
    parser.add_argument(
        "--roundtrips",
        default=",".join(DEFAULT_ROUNDTRIPS),
        help="Comma-separated subset of: {}".format(",".join(DEFAULT_ROUNDTRIPS)),
    )
    parser.add_argument(
        "--enable-docker",
        action="store_true",
        help="Required to opt into the docker leg (heavy, requires daemon)",
    )
    parser.add_argument(
        "--keep-artifacts",
        action="store_true",
        help="Skip docker teardown and tmp-dir cleanup (for debugging)",
    )
    parser.add_argument(
        "--no-save", action="store_true", help="Skip writing the report to disk"
    )
    args = parser.parse_args()

    requested_roundtrips = [r.strip() for r in args.roundtrips.split(",") if r.strip()]
    unknown = [r for r in requested_roundtrips if r not in DEFAULT_ROUNDTRIPS]
    if unknown:
        sys.exit("Unknown roundtrip(s): {}".format(", ".join(unknown)))
    if "docker" in requested_roundtrips and not args.enable_docker:
        logger.warning(
            "docker leg requested but --enable-docker not passed; dropping it"
        )
        requested_roundtrips = [r for r in requested_roundtrips if r != "docker"]
    if not requested_roundtrips:
        sys.exit("No roundtrips selected")

    err = _preflight(
        enable_docker=("docker" in requested_roundtrips), base_url=args.base_url
    )
    if err:
        sys.exit("Preflight failed: {}".format(err))

    manifest = _load_manifest()
    tests = manifest.get("tests", [])
    filter_tags = [t.strip() for t in args.tags.split(",")] if args.tags else None
    tests = _filter_tests(tests, args.filter_name, filter_tags)
    if not tests:
        sys.exit("No tests matched the filter criteria")

    os.makedirs(REPORTS_DIR, exist_ok=True)
    ts = time.strftime("%Y%m%d-%H%M%S")
    report_path = (
        os.devnull
        if args.no_save
        else os.path.join(REPORTS_DIR, "qa-{}.json".format(ts))
    )

    logger.info(
        "Running %d test(s) × roundtrips=%s against %s",
        len(tests),
        ",".join(requested_roundtrips),
        args.base_url,
    )

    report = asyncio.run(
        _drive(
            args.base_url,
            tests,
            requested_roundtrips,
            report_path,
            keep_artifacts=args.keep_artifacts,
        )
    )

    _print_summary(report)
    if not args.no_save:
        print("Report saved to: {}".format(report_path))


if __name__ == "__main__":
    main()
