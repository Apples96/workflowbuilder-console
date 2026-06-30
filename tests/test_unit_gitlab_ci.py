"""
Unit tests for the GitLab CI pipeline definition.

These tests treat `.gitlab-ci.yml` as a contract: shape, jobs, and triggers
must stay aligned with the policy that gates merges into main. They guard
against accidental regressions like dropping the unit-test job, forgetting
to require LIGHTON_API_KEY for integration tests, or letting the heavy
browser suite slip out of `when: manual` and start blocking every MR.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit


REPO_ROOT = Path(__file__).resolve().parent.parent
CI_PATH = REPO_ROOT / ".gitlab-ci.yml"


@pytest.fixture(scope="module")
def ci_config() -> dict:
    """Load and parse `.gitlab-ci.yml` once per module.

    Fails loudly if the file is missing or malformed so downstream tests
    don't silently skip the contract checks.
    """
    assert CI_PATH.is_file(), (
        f".gitlab-ci.yml not found at {CI_PATH}. The CI gate has been removed."
    )
    with CI_PATH.open(encoding="utf-8") as fh:
        loaded = yaml.safe_load(fh)
    assert isinstance(loaded, dict), (
        f".gitlab-ci.yml must parse as a mapping at the top level, got "
        f"{type(loaded).__name__}"
    )
    return loaded


class TestPipelineSkeleton:
    """Top-level pipeline structure and triggers."""

    def test_yaml_file_is_present_at_repo_root(self):
        """Without the file, GitLab refuses to run any pipeline at all."""
        assert CI_PATH.is_file(), f"Expected {CI_PATH} to exist."

    # The mapping check that used to live here was redundant with the
    # `assert isinstance(loaded, dict)` inside the ci_config fixture: any
    # non-mapping document would error all downstream tests at fixture
    # setup, which is louder than this test would have been.

    def test_pipeline_has_no_includes(self, ci_config: dict):
        """If `include:` is added, every other shape assertion in this module
        becomes a partial check — a job moved into an included file is
        invisible here. Re-evaluate this guard before adding includes."""
        assert "include" not in ci_config, (
            "Pipeline now uses `include:` — these tests only inspect the "
            "main file and will silently miss anything in included files. "
            "Update the test module to follow includes before merging."
        )

    @pytest.mark.xfail(
        reason=(
            "CI deliberately disabled in .gitlab-ci.yml (workflow.rules: "
            "[{when: never}]) on 2026-05-08 — see the header comment in "
            ".gitlab-ci.yml. Remove this xfail when the disable block is "
            "reverted and a working runner is registered."
        ),
        strict=True,
    )
    def test_pipeline_runs_on_push_and_merge_requests(self, ci_config: dict):
        """The whole point of the gate: every push AND every MR must trigger.

        Only `workflow:rules` controls whether a pipeline starts at all —
        per-job `rules:` only filter which jobs run inside an already-launched
        pipeline. Restricting the source check to `workflow.rules` catches
        the silent-failure case where someone removes a source from
        `workflow.rules` but leaves it on a single job's `rules:` (which
        would not start any pipeline at all).
        """
        sources = _collect_workflow_pipeline_sources(ci_config)
        assert "push" in sources, (
            f"workflow.rules does not trigger on `push` events. Found: {sorted(sources)}"
        )
        assert "merge_request_event" in sources, (
            f"workflow.rules does not trigger on merge requests. Found: {sorted(sources)}"
        )

    @pytest.mark.xfail(
        reason=(
            "CI deliberately disabled in .gitlab-ci.yml (workflow.rules: "
            "[{when: never}]) on 2026-05-08 — see the header comment in "
            ".gitlab-ci.yml. Remove this xfail when the disable block is "
            "reverted and a working runner is registered."
        ),
        strict=True,
    )
    def test_pipeline_does_not_double_run_for_branches_with_open_mrs(
        self, ci_config: dict
    ):
        """A branch with an open MR must run ONE pipeline per push, not two.

        Without a `CI_OPEN_MERGE_REQUESTS` guard, both `push` and
        `merge_request_event` rules fire on every MR-branch push, yielding
        a wasteful detached MR pipeline alongside the branch pipeline.
        Pin the standard idiom that suppresses the push pipeline whenever
        an MR is already open.
        """
        rules = (ci_config.get("workflow") or {}).get("rules") or []
        suppress_when_mr_open = any(
            isinstance(r, dict)
            and r.get("when") == "never"
            and "CI_OPEN_MERGE_REQUESTS" in (r.get("if") or "")
            and "push" in (r.get("if") or "")
            for r in rules
        )
        assert suppress_when_mr_open, (
            "workflow.rules must suppress the push pipeline when an MR is "
            'open (use `$CI_PIPELINE_SOURCE == "push" && '
            "$CI_OPEN_MERGE_REQUESTS` with `when: never`). Otherwise every "
            f"MR-branch push spawns two pipelines. Got rules: {rules}"
        )


class TestUnitJob:
    """`test-unit`: fast pytest -m unit subset, no API keys, gates the MR."""

    def test_job_is_defined(self, ci_config: dict):
        """The pipeline needs a dedicated unit job that does not need secrets."""
        assert "test-unit" in ci_config, (
            "Job `test-unit` missing from .gitlab-ci.yml. Found jobs: "
            f"{sorted(_iter_job_names(ci_config))}"
        )

    def test_job_runs_pytest_with_unit_marker(self, ci_config: dict):
        """If the marker drifts, the job either silently runs nothing or
        runs the full suite (and fails for missing API keys)."""
        script = _flatten_script(ci_config["test-unit"].get("script", []))
        assert "pytest" in script, (
            f"test-unit script must invoke pytest. Got:\n{script}"
        )
        marker = _extract_pytest_marker(script)
        assert marker == "unit", (
            f"test-unit must use `-m unit` (the bare marker), so it stays "
            f"fast and key-free. Got marker={marker!r} from script:\n{script}"
        )

    def test_job_does_not_reference_lighton_api_key(self, ci_config: dict):
        """The unit subset must NOT depend on LIGHTON_API_KEY — that's the
        whole point of the split. Inspecting just the job dict misses the
        common silent-failure pattern of a top-level `variables:` or
        `default:` block leaking the variable into every job; this assertion
        therefore renders the whole resolved view (job + default + global
        variables) before checking."""
        job = ci_config["test-unit"]
        default_block = ci_config.get("default") or {}
        global_vars = ci_config.get("variables") or {}
        rendered = "\n".join(
            [
                yaml.safe_dump(job, sort_keys=True),
                yaml.safe_dump(default_block, sort_keys=True),
                yaml.safe_dump(global_vars, sort_keys=True),
            ]
        )
        assert "LIGHTON_API_KEY" not in rendered, (
            "test-unit (or its inherited default/global variables) "
            f"references LIGHTON_API_KEY. Resolved view:\n{rendered}"
        )

    def test_job_runs_automatically_not_manual(self, ci_config: dict):
        """A manual unit gate would not gate anything."""
        job = ci_config["test-unit"]
        assert job.get("when", "on_success") != "manual", (
            "test-unit must NOT be `when: manual` — it gates every push and MR."
        )

    def test_job_does_not_allow_failure(self, ci_config: dict):
        """The MR description and CLAUDE.md both call test-unit "Blocking".
        `allow_failure: true` would silently demote it to a warning, leaving
        the gate green even when unit tests fail."""
        job = ci_config["test-unit"]
        assert job.get("allow_failure", False) is False, (
            f"test-unit must not have `allow_failure: true`. Got: {job.get('allow_failure')!r}"
        )

    def test_job_uploads_cobertura_coverage_artifact(self, ci_config: dict):
        """Several modules (`combiner`, `static_analyzer`, `prompts/loader`)
        are exercised exclusively by `test_unit_*.py`. Without this job
        also uploading Cobertura, those files would show 0% in the MR
        widget even though they are well covered. GitLab merges multiple
        coverage_report uploads across jobs in the same pipeline, so both
        test-unit and test-integration contributing produces the union."""
        job = ci_config["test-unit"]
        report = job.get("artifacts", {}).get("reports", {}).get("coverage_report", {})
        assert report.get("coverage_format") == "cobertura", (
            "test-unit must declare `artifacts.reports.coverage_report` "
            f"(cobertura) so unit-only paths show in the MR widget. Got: {report!r}"
        )
        assert report.get("path"), "coverage_report.path must be set"
        script = _flatten_script(job.get("script", []))
        assert "--cov=api" in script and "--cov-report=xml" in script, (
            "test-unit must run with --cov=api --cov-report=xml so the "
            f"Cobertura artifact has data. Got:\n{script}"
        )


class TestUnitMarkerHygiene:
    """Files named `test_unit_*.py` MUST be collected by `pytest -m unit`.

    The job-level contract (test-unit invokes `-m unit`) is necessary but
    not sufficient: a file that forgets `pytestmark = pytest.mark.unit` (or
    individual `@pytest.mark.unit` decorators on every test) is silently
    excluded from the fast lane and re-runs in the integration lane with
    live-server overhead. This walks every test_unit_*.py file in tests/
    and asserts at least one collected test under `-m unit`.
    """

    def test_every_test_unit_file_is_collected_under_unit_marker(self):
        """Catch the silent-failure case where a `test_unit_*.py` module is
        named like a unit test but its tests aren't marked `unit`."""
        unit_files = sorted((REPO_ROOT / "tests").glob("test_unit_*.py"))
        assert unit_files, (
            "No tests/test_unit_*.py files found — repository layout has "
            "changed; update this contract test to match."
        )

        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "tests",
                "-m",
                "unit",
                "--collect-only",
                "-q",
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, (
            "pytest --collect-only -m unit failed:\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        collected = result.stdout

        missing: list[str] = []
        for path in unit_files:
            relpath = path.relative_to(REPO_ROOT).as_posix()
            if relpath not in collected:
                missing.append(relpath)

        assert not missing, (
            "These tests/test_unit_*.py files are NOT collected under "
            "`pytest -m unit`. Add `pytestmark = pytest.mark.unit` at module "
            "top so they run in the fast lane:\n  - " + "\n  - ".join(missing)
        )


class TestIntegrationJob:
    """`test-integration`: full suite, needs the API key, uploads coverage XML."""

    def test_job_is_defined(self, ci_config: dict):
        """The integration gate is the second half of the test policy."""
        assert "test-integration" in ci_config, (
            "Job `test-integration` missing from .gitlab-ci.yml. Found: "
            f"{sorted(_iter_job_names(ci_config))}"
        )

    def test_job_invokes_full_pytest_suite(self, ci_config: dict):
        """The full suite (no `-m unit` filter) is what catches integration
        regressions. We accept either no `-m` filter at all (truly full) or
        an explicit `-m "not unit"` (deduplicated against test-unit). Any
        bare `-m unit` would shrink the gate back to the unit subset."""
        script = _flatten_script(ci_config["test-integration"].get("script", []))
        assert "pytest" in script, f"test-integration must call pytest. Got:\n{script}"
        marker = _extract_pytest_marker(script)
        assert marker is None or marker == "not unit", (
            "test-integration must run the FULL suite. Marker must be unset "
            f"or `not unit`, got {marker!r}. Script:\n{script}"
        )

    @pytest.mark.parametrize(
        "var_name,reason",
        [
            (
                "LIGHTON_API_KEY",
                "the integration suite hits live Paradigm endpoints; without "
                "a fail-fast guard the job spends ~5 min on auth-failed calls",
            ),
            (
                "ANTHROPIC_API_KEY",
                "tests/test_workflow_api.py:359 and tests/test_integration.py:265 "
                'call pytest.skip("ANTHROPIC_API_KEY non définie") when the '
                "env is unset — without a fail-fast guard those tests silently "
                "skip and the gate goes green with workflow-creation coverage gone",
            ),
        ],
    )
    def test_required_secrets_have_failfast_guards(
        self, ci_config: dict, var_name: str, reason: str
    ):
        """Each required CI secret must have a `${VAR:?...}` POSIX guard so
        missing-secret runs abort in <1s, instead of running for minutes
        and either failing with cryptic auth errors (LIGHTON_API_KEY) or
        going green with whole test classes silently skipped
        (ANTHROPIC_API_KEY)."""
        job = ci_config["test-integration"]
        combined = (
            _flatten_script(job.get("before_script", []))
            + "\n"
            + _flatten_script(job.get("script", []))
        )
        pattern = rf"\$\{{\s*{var_name}\s*:\?"
        assert re.search(pattern, combined), (
            f"test-integration must guard {var_name} with `${{{var_name}:?...}}` — {reason}.\n"
            f"before_script + script:\n{combined}"
        )

    @pytest.mark.parametrize("var_name", ["LIGHTON_API_KEY", "ANTHROPIC_API_KEY"])
    def test_failfast_guards_run_before_pip_install(
        self, ci_config: dict, var_name: str
    ):
        """Each guard's whole reason for existing is to abort *before* the
        multi-second pip install. If `pip install` appears in `before_script`,
        the guard must also be in `before_script` and ahead of it."""
        job = ci_config["test-integration"]
        before_script_lines = _as_script_lines(job.get("before_script", []))
        guard_re = re.compile(rf"\$\{{\s*{var_name}\s*:\?")
        pip_re = re.compile(r"\bpip\s+install\b")
        guard_idx = next(
            (i for i, line in enumerate(before_script_lines) if guard_re.search(line)),
            -1,
        )
        pip_idx = next(
            (i for i, line in enumerate(before_script_lines) if pip_re.search(line)),
            -1,
        )
        # If neither is in before_script, the secret-guard test above
        # catches the missing guard. We only enforce ordering when both
        # live in the same before_script.
        if guard_idx != -1 and pip_idx != -1:
            assert guard_idx < pip_idx, (
                f"{var_name} guard must run BEFORE pip install in before_script "
                "(otherwise the failure surfaces only after pip completes). "
                f"before_script:\n{before_script_lines}"
            )

    def test_job_uploads_cobertura_coverage_artifact(self, ci_config: dict):
        """GitLab's MR coverage widget consumes Cobertura XML uploaded as
        `artifacts:reports:coverage_report`. Without it, MRs lose the
        per-line coverage diff that reviewers rely on."""
        job = ci_config["test-integration"]
        artifacts = job.get("artifacts", {})
        reports = artifacts.get("reports", {})
        coverage_report = reports.get("coverage_report", {})
        assert coverage_report.get("coverage_format") == "cobertura", (
            "test-integration must declare "
            "`artifacts.reports.coverage_report.coverage_format: cobertura`. "
            f"Got: {coverage_report!r}"
        )
        assert coverage_report.get("path"), (
            "coverage_report.path must point to the generated XML file. "
            f"Got: {coverage_report!r}"
        )

    def test_artifacts_only_uploaded_on_success(self, ci_config: dict):
        """`when: always` uploads `coverage.xml` even on test failures —
        pytest-cov writes a partial XML with the measurement up to the
        failure, and GitLab's Cobertura widget then shows that misleading
        percentage on the MR. `on_success` (or unset, which defaults to
        on_success) is the only safe value for a coverage artifact."""
        job = ci_config["test-integration"]
        when = job.get("artifacts", {}).get("when", "on_success")
        assert when == "on_success", (
            f"test-integration.artifacts.when must be `on_success` (or "
            f"unset). `when: {when}` uploads partial coverage XML on test "
            "failures and pollutes the MR coverage widget with misleading "
            "percentages."
        )

    def test_job_script_emits_coverage_xml(self, ci_config: dict):
        """The artifact path is meaningless if pytest never writes the XML.
        Pin the literal `--cov-report=xml` token rather than `xml in script`,
        which would happily pass on `--cov-report=html` if any stray "xml"
        substring appeared in a comment or filename."""
        script = _flatten_script(ci_config["test-integration"].get("script", []))
        assert "--cov" in script, (
            f"test-integration must invoke pytest --cov to produce coverage data. Got:\n{script}"
        )
        assert "--cov-report=xml" in script, (
            "test-integration must request the xml coverage report literally "
            f"(`--cov-report=xml[:path]`). Got:\n{script}"
        )

    def test_coverage_targets_api_package(self, ci_config: dict):
        """`--cov` without an explicit source argument produces nonsense
        on a multi-package repo, and `--cov=tests` would invert the report
        to cover the test files instead of production code. Pin `--cov=api`
        so a future mutation breaks the contract test rather than silently
        flipping the meaning of the coverage number."""
        script = _flatten_script(ci_config["test-integration"].get("script", []))
        assert "--cov=api" in script, (
            "test-integration must use `--cov=api` so coverage measures the "
            f"production code, not the test files. Got:\n{script}"
        )

    def test_coverage_xml_path_matches_artifact_path(self, ci_config: dict):
        """The path written by pytest-cov (`--cov-report=xml:<path>`) must
        equal the path read by the artifact upload
        (`artifacts.reports.coverage_report.path`). Otherwise GitLab logs a
        warning, the job stays green, and the MR widget shows empty coverage.
        """
        job = ci_config["test-integration"]
        script = _flatten_script(job.get("script", []))
        m = re.search(r"--cov-report=xml(?::([^\s]+))?", script)
        assert m, "test-integration must invoke `--cov-report=xml` (or `xml:<path>`)."
        # pytest-cov defaults to `coverage.xml` in cwd when no path is given.
        cov_path = m.group(1) or "coverage.xml"
        artifact_path = (
            job.get("artifacts", {})
            .get("reports", {})
            .get("coverage_report", {})
            .get("path")
        )
        assert cov_path == artifact_path, (
            f"--cov-report writes to {cov_path!r} but artifact upload reads "
            f"from {artifact_path!r}. Mismatch silently uploads no XML and "
            "the MR widget shows empty coverage."
        )

    def test_job_runs_automatically_not_manual(self, ci_config: dict):
        """The integration gate must not be opt-in."""
        job = ci_config["test-integration"]
        assert job.get("when", "on_success") != "manual", (
            "test-integration must NOT be `when: manual` — it gates every push and MR."
        )


class TestBrowserJob:
    """`test-browser`: Playwright suite, opt-in via `when: manual`."""

    def test_job_is_defined(self, ci_config: dict):
        """Even though it's manual, the job must exist so reviewers can
        trigger it from the MR pipeline view without copy-pasting commands."""
        assert "test-browser" in ci_config, (
            "Job `test-browser` missing from .gitlab-ci.yml. Found: "
            f"{sorted(_iter_job_names(ci_config))}"
        )

    def test_job_is_when_manual(self, ci_config: dict):
        """Playwright pulls a ~150MB Chromium binary; we don't want that on
        every push. Manual gating keeps the default pipeline fast."""
        job = ci_config["test-browser"]
        when = job.get("when") or _collect_when_from_rules(job)
        assert when == "manual", f"test-browser must be `when: manual`. Got: {when!r}"

    def test_job_runs_browser_test_directory(self, ci_config: dict):
        """The job must actually invoke the Playwright suite at tests/browser/.
        Otherwise the pipeline button is a decoy."""
        script = _flatten_script(ci_config["test-browser"].get("script", []))
        assert "tests/browser" in script, (
            f"test-browser must run `pytest tests/browser`. Got:\n{script}"
        )

    def test_job_does_not_block_pipeline(self, ci_config: dict):
        """Even if a manual job is started and fails, it must not retroactively
        fail the pipeline that already merged. `allow_failure: true` is the
        GitLab idiom for this; manual jobs are also non-blocking by default,
        so we accept either."""
        job = ci_config["test-browser"]
        allow_failure = job.get("allow_failure")
        assert allow_failure is None or allow_failure is True, (
            f"test-browser allow_failure must be unset or true. Got: {allow_failure!r}"
        )

    def test_job_runs_playwright_install(self, ci_config: dict):
        """Without `playwright install`, the suite errors at import time
        complaining about missing browser binaries. With `--with-deps`
        Playwright also pulls the OS libs the headless browser needs on
        slim images. Pin both because the YAML comment promises both."""
        before_script = _flatten_script(
            ci_config["test-browser"].get("before_script", [])
        )
        assert "playwright install" in before_script, (
            "test-browser must `playwright install` Chromium in before_script. "
            f"Got:\n{before_script}"
        )
        assert "--with-deps" in before_script, (
            "test-browser must use `playwright install --with-deps` so the "
            "headless browser's OS libraries are pulled on python:3.11-slim. "
            f"Got:\n{before_script}"
        )

    def test_job_cache_key_includes_dev_requirements(self, ci_config: dict):
        """test-browser installs from requirements-dev.txt; if the cache key
        does not include that file, edits to dev deps don't invalidate the
        per-job cache and stale wheels are silently reused."""
        cache_key = (
            ci_config["test-browser"].get("cache", {}).get("key", {}).get("files", [])
        )
        assert "requirements-dev.txt" in cache_key, (
            "test-browser.cache.key.files must include `requirements-dev.txt` "
            f"so dev-dep edits invalidate the cache. Got: {cache_key}"
        )


class TestLintJob:
    """`lint`: ruff check that mirrors the local Stop hook so contributors
    without that hook can't land lint regressions through CI.
    """

    def test_job_is_defined(self, ci_config: dict):
        """A lint job must exist alongside the test jobs — see ruff.toml."""
        assert "lint" in ci_config, (
            "Job `lint` missing from .gitlab-ci.yml. Found jobs: "
            f"{sorted(_iter_job_names(ci_config))}"
        )

    def test_job_runs_ruff_check(self, ci_config: dict):
        """The local Stop hook runs `ruff check api/ tests/`; CI must do the
        same so that a contributor working without the Stop hook still gets
        the same gate."""
        script = _flatten_script(ci_config["lint"].get("script", []))
        assert re.search(r"\bruff\s+check\b", script), (
            f"lint must run `ruff check`. Got:\n{script}"
        )

    def test_job_runs_automatically_not_manual(self, ci_config: dict):
        """A manual lint gate would not gate anything."""
        job = ci_config["lint"]
        assert job.get("when", "on_success") != "manual"


class TestPipelineInvariants:
    """Cross-cutting invariants that don't belong to any single job.

    These tests pin behaviors documented in YAML comments so a refactor
    that drops or contradicts the comment also fails the contract test.
    """

    def test_default_block_is_interruptible(self, ci_config: dict):
        """Without `interruptible: true`, a fast follow-up push leaves the
        previous pipeline running until completion — burning runner minutes
        and delaying the new pipeline behind a queue."""
        default = ci_config.get("default") or {}
        assert default.get("interruptible") is True, (
            "default.interruptible must be true so superseded pipelines are "
            f"killed. Got: {default.get('interruptible')!r}"
        )

    def test_pip_cache_dir_matches_cache_paths(self, ci_config: dict):
        """The `pip install --cache-dir <path>` argument must be a child of
        a cached path; otherwise pip writes to a directory that GitLab does
        not persist between jobs and the cache is a no-op."""
        cache_paths = (ci_config.get("default") or {}).get("cache", {}).get("paths", [])
        before_script = _flatten_script(
            (ci_config.get("default") or {}).get("before_script", [])
        )
        m = re.search(r"--cache-dir\s+(\S+)", before_script)
        assert m, "default before_script must use `pip install --cache-dir <path>`."
        cache_dir = m.group(1).rstrip("/")
        ok = any(
            cache_dir == p.rstrip("/") or cache_dir.startswith(p.rstrip("/") + "/")
            for p in cache_paths
        )
        assert ok, (
            f"pip --cache-dir={cache_dir!r} is not under any cache path "
            f"{cache_paths!r}; the cache is a silent no-op. "
        )


class TestDocumentation:
    """The CI setup must be documented for contributors.

    We accept either CLAUDE.md or README.md as the home for the section.
    Markers must co-occur within a single file: concatenating both would let
    a stray "manual" in README and an unrelated "test-browser" mention in
    CLAUDE.md silently satisfy the manual-browser-job check.
    """

    @pytest.fixture(scope="class")
    def doc_files(self) -> dict[str, str]:
        """Return a {filename: contents} map for the candidate doc files.

        Missing files map to "" rather than raising, so the suite runs even
        if README.md is later split or removed — the per-file co-occurrence
        check below still catches "neither file documents X".
        """
        files: dict[str, str] = {}
        for name in ("README.md", "CLAUDE.md"):
            path = REPO_ROOT / name
            try:
                files[name] = path.read_text(encoding="utf-8")
            except FileNotFoundError:
                files[name] = ""
        return files

    def test_docs_mention_gitlab_ci_yml(self, doc_files: dict[str, str]):
        """Without a doc reference, contributors don't know the gate exists."""
        assert any(".gitlab-ci.yml" in text for text in doc_files.values()), (
            "Neither README.md nor CLAUDE.md mentions .gitlab-ci.yml — "
            "contributors must be able to find the CI gate from the docs."
        )

    @pytest.mark.parametrize("var_name", ["LIGHTON_API_KEY", "ANTHROPIC_API_KEY"])
    def test_docs_mention_required_secret(
        self, doc_files: dict[str, str], var_name: str
    ):
        """Each required CI secret must be documented alongside a CI-context
        phrase in the same doc file. Contributors who fork the repo need to
        know which variables they must configure in their fork's CI."""
        ci_phrases = (
            "CI secret",
            "CI variable",
            "CI/CD",
            "Settings → CI",
            "GitLab CI",
            "CI environment",
            "secret variable",
        )
        ok = any(
            var_name in text and any(p in text for p in ci_phrases)
            for text in doc_files.values()
        )
        assert ok, (
            f"No single doc file mentions {var_name} in a CI context. "
            f"Expected one of {ci_phrases} alongside the variable name."
        )

    def test_docs_mention_manual_browser_job(self, doc_files: dict[str, str]):
        """The manual gating is non-obvious — contributors might assume the
        browser suite runs on every push and miss regressions until release.

        We require an explicit `test-browser` mention plus the word `manual`
        within the same doc file. A bare `manual` + an unrelated `Playwright`
        section would not satisfy the contract."""
        ok = any(
            "test-browser" in text and "manual" in text for text in doc_files.values()
        )
        assert ok, (
            "No doc file documents `test-browser` as `manual`. The exact "
            "phrasing isn't pinned, but both tokens must co-occur in the "
            "same file."
        )

    def test_no_stale_no_ci_disclaimer(self, doc_files: dict[str, str]):
        """The CLAUDE.md once said 'No CI/CD pipeline yet — test locally
        before pushing'. That sentence is now wrong; leaving it in tells
        contributors they have no CI gate when they do."""
        offenders = [
            name for name, text in doc_files.items() if "No CI/CD pipeline yet" in text
        ]
        assert not offenders, (
            f"Stale 'No CI/CD pipeline yet' disclaimer still present in: {offenders}"
        )


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


# `workflow:rules` supports two `if:` styles: literal equality (`==`) and
# regex match (`=~ /.../`). Per-job `rules:` accept the same syntax.
_PIPELINE_SOURCES = ("push", "merge_request_event", "web", "schedule", "api", "trigger")


def _collect_workflow_pipeline_sources(ci_config: dict) -> set[str]:
    """Return the set of `$CI_PIPELINE_SOURCE` values that can launch the pipeline.

    Only inspects `workflow.rules`. Per-job `rules:` blocks decide which
    jobs run *inside* an already-launched pipeline; they do not start
    pipelines, so they are irrelevant for the trigger-source contract.
    """
    sources: set[str] = set()
    workflow_block = ci_config.get("workflow") or {}
    for rule in workflow_block.get("rules", []) or []:
        sources.update(_extract_sources_from_rule(rule))
    return sources


def _collect_when_from_rules(job: dict) -> str | None:
    """If every `rules:` entry sets the same `when:`, return that value.

    GitLab evaluates rules top-to-bottom; the matching rule's `when:` wins.
    Without simulating the matcher we cannot tell which rule fires, so we
    only report a value when *every* rule agrees — that's the only case
    where the effective `when:` is unambiguous from static inspection.
    Returns None for mixed or empty rules; callers should fall back to the
    job-level `when:` field.
    """
    rules = job.get("rules") or []
    when_values = {rule.get("when") for rule in rules if isinstance(rule, dict)}
    when_values.discard(None)
    if len(when_values) == 1:
        (only,) = when_values
        return only
    return None


# Top-level GitLab-CI keywords that are NOT jobs. From
# https://docs.gitlab.com/ee/ci/yaml/#available-cicd-keywords. New keywords
# get added occasionally, so the heuristic below also positively identifies
# jobs by the presence of `script:`, `extends:`, or `trigger:`.
#
# `pages` is intentionally NOT in this set: it's a conventional job name
# (the GitLab Pages deploy job), not a top-level keyword. If we hide it
# from `_iter_job_names`, a real `pages:` job is silently excluded from
# job-completeness checks.
_RESERVED_TOP_LEVEL_KEYS = frozenset(
    {
        "default",
        "include",
        "stages",
        "variables",
        "workflow",
        "image",
        "services",
        "before_script",
        "after_script",
        "cache",
        "spec",
        "hooks",
    }
)


def _iter_job_names(ci_config: dict) -> list[str]:
    """Return job names from a parsed CI config.

    Combines two heuristics — exclusion of known reserved keywords AND
    positive identification by the presence of job-defining keys — so an
    unknown future keyword does not get classified as a job, and a job
    using only `extends:` is not missed.
    """
    JOB_KEYS = {"script", "extends", "trigger", "run"}
    names: list[str] = []
    for key, value in ci_config.items():
        if not isinstance(value, dict):
            continue
        if key in _RESERVED_TOP_LEVEL_KEYS:
            continue
        if key.startswith("."):
            # `.hidden` template jobs are never executed; treat as non-jobs.
            continue
        if not (set(value) & JOB_KEYS):
            continue
        names.append(key)
    return names


def _as_script_lines(script_field) -> list[str]:
    """Return a job's `script` / `before_script` field as a list of strings.

    Raises TypeError on unrecognised shapes (e.g. `!reference [other, script]`)
    so a refactor that changes the shape fails loudly here rather than
    silently bypassing every assertion that walks the script.
    """
    if script_field is None:
        return []
    if isinstance(script_field, str):
        return [script_field]
    if isinstance(script_field, list):
        return [str(line) for line in script_field]
    raise TypeError(
        f"Unsupported script field type: {type(script_field).__name__}. "
        "If this is a `!reference` tag or similar, update _as_script_lines "
        "to follow it before re-running these contract tests."
    )


def _flatten_script(script_field) -> str:
    """Join a script field into a single string for substring inspection."""
    return "\n".join(_as_script_lines(script_field))


_MARKER_ARG_RE = re.compile(r"""(?<!\S)-m\s+(?:"([^"]+)"|'([^']+)'|([^\s"']+))""")
_PYTEST_TOKEN_RE = re.compile(r"\bpytest\b")


def _extract_pytest_marker(script: str) -> str | None:
    """Return the argument of `pytest -m`, or None.

    Handles double-quoted, single-quoted, and bare forms — including
    multi-word markers like `-m "not unit"`. Returns the literal marker
    expression (e.g., `"unit"`, `"not unit"`) without surrounding quotes.

    Two silent-failure modes the simpler "find any -m" approach gets wrong:

    1. **Shell comments** — `# -m secret\\npytest -m unit` would otherwise
       return `"secret"`. We skip lines whose first non-whitespace char is
       `#` before scanning.

    2. **`python -m pytest -m unit`** — the first `-m` is python's module
       flag, not pytest's marker flag. We anchor by requiring the `pytest`
       token to appear before the `-m`, then search for the marker only in
       the remainder of that line.

    Substring matching is too lax for this contract: `"-m unit" in script`
    returns True for `pytest -m "not unit"` (a one-character refactor that
    silently flips the gate).
    """
    for raw_line in script.splitlines():
        if raw_line.lstrip().startswith("#"):
            continue
        token = _PYTEST_TOKEN_RE.search(raw_line)
        if not token:
            continue
        rest = raw_line[token.end() :]
        m = _MARKER_ARG_RE.search(rest)
        if m:
            return m.group(1) or m.group(2) or m.group(3)
    return None


# Match either `$CI_PIPELINE_SOURCE == "push"` (literal) or
# `$CI_PIPELINE_SOURCE =~ /(?:^|\|)push(?:\||$)/` (regex). For the regex
# form we extract every alternative inside the pattern body.
_LITERAL_RE = re.compile(r"""\$CI_PIPELINE_SOURCE\s*==\s*["']([^"']+)["']""")
_REGEX_RE = re.compile(r"""\$CI_PIPELINE_SOURCE\s*=~\s*/([^/]+)/""")


def _extract_sources_from_rule(rule: dict | str) -> set[str]:
    """Extract pipeline-source values from a single rule entry.

    Supports both supported `if:` forms:
    * literal: `$CI_PIPELINE_SOURCE == "push"`
    * regex:   `$CI_PIPELINE_SOURCE =~ /^(push|merge_request_event)$/`

    A rule without `if:` (e.g., a bare `when:` rule) returns an empty set.
    """
    if not isinstance(rule, dict):
        return set()
    if_clause = rule.get("if", "")
    if not isinstance(if_clause, str):
        return set()
    found: set[str] = set()
    for match in _LITERAL_RE.finditer(if_clause):
        found.add(match.group(1))
    for match in _REGEX_RE.finditer(if_clause):
        # Strip anchors and split on regex alternation. This is a deliberate
        # subset — anything more elaborate than `^a|b|c$` would need a real
        # regex parser. Surface the limitation by adding the raw match.
        body = match.group(1).strip("^$")
        for alt in body.split("|"):
            alt = alt.strip().strip("()").strip()
            if alt in _PIPELINE_SOURCES:
                found.add(alt)
    return {s for s in found if s in _PIPELINE_SOURCES}
