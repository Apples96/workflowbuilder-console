"""Docker roundtrip: export tarball → docker compose up → exec the
vendored ``execute_workflow`` inside the running web container → assert
completion → tear everything down.

We invoke the bundled ``workflow_package.combined.execute_workflow``
directly via ``docker compose exec`` rather than driving the Django
login/CSRF/form path. The HTTP layer is just orchestration; the
load-bearing artifact under test is the vendored workflow_package
(combined.py + paradigm_client.py) running with Paradigm credentials
from inside the freshly-built container. Booting the full stack —
postgres, web-init migrations, gunicorn, qworker, nginx — proves the
deployment scaffold works; the exec proves the bundled code does.
"""

import json
import logging
import os
import secrets
import shutil
import socket
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

logger = logging.getLogger(__name__)


PROJECT_ROOT = Path(__file__).resolve().parents[3]


def _free_port() -> int:
    """Pick a free TCP port on localhost for the nginx host mapping."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _resolve_doc_path(doc_path: str) -> Path:
    for candidate in (
        PROJECT_ROOT / doc_path,
        PROJECT_ROOT / "tests" / "e2e-workflows" / doc_path,
    ):
        if candidate.exists():
            return candidate
    raise FileNotFoundError("Could not resolve doc path: {}".format(doc_path))


def _write_env_file(env_path: Path, paradigm_api_key: str) -> None:
    """Write a runnable docker-api.env from the rendered example template.

    The example file is already valid Jinja-rendered output (workflow_slug
    + default_admin_email substituted at export time). We just need to
    fill in the secrets validate-env.sh requires.
    """
    superuser_password = secrets.token_urlsafe(20)
    secret_key = secrets.token_urlsafe(64)
    postgres_password = secrets.token_urlsafe(24)
    db_password = postgres_password

    src = env_path.parent / "docker-api.env.example"
    text = src.read_text(encoding="utf-8")
    text = text.replace("SECRET_KEY=", "SECRET_KEY={}".format(secret_key))
    text = text.replace(
        "POSTGRES_PASSWORD=", "POSTGRES_PASSWORD={}".format(postgres_password), 1
    )
    text = text.replace("DB_PASSWORD=", "DB_PASSWORD={}".format(db_password), 1)
    text = text.replace(
        "PARADIGM_API_KEY=", "PARADIGM_API_KEY={}".format(paradigm_api_key), 1
    )
    text = text.replace(
        "DJANGO_SUPERUSER_PASSWORD=",
        "DJANGO_SUPERUSER_PASSWORD={}".format(superuser_password),
        1,
    )
    env_path.write_text(text, encoding="utf-8")


def _write_compose_override(workdir: Path, host_port: int) -> None:
    """Override nginx port mapping so concurrent QA runs don't fight port 80."""
    override = workdir / "docker-compose.override.yml"
    override.write_text(
        "services:\n"
        "  nginx:\n"
        "    ports: !override\n"
        f'      - "127.0.0.1:{host_port}:80"\n',
        encoding="utf-8",
    )


def _run(cmd: List[str], cwd: Path, timeout: int = 600) -> subprocess.CompletedProcess:
    """Run a subprocess, capture output, never raise on non-zero."""
    return subprocess.run(
        cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout
    )


def _compose(project_name: str, *args: str) -> List[str]:
    """Build a ``docker compose`` invocation that picks up docker-api.env for
    variable interpolation in docker-compose.yml.

    Without ``--env-file``, ``${POSTGRES_DB}`` etc. inside the compose file
    expand from the shell env (not from docker-api.env, which is only read
    via the per-service ``env_file:`` directive). That mismatch made the
    db service start with blank credentials on first try.
    """
    return [
        "docker",
        "compose",
        "--env-file",
        "docker-api.env",
        "-p",
        project_name,
        *args,
    ]


def _wait_for_healthz(host_port: int, max_seconds: int = 240) -> bool:
    """Poll nginx/healthz until 200 OK or timeout."""
    deadline = time.time() + max_seconds
    url = "http://127.0.0.1:{}/healthz".format(host_port)
    while time.time() < deadline:
        try:
            with httpx.Client(timeout=5.0) as c:
                r = c.get(url)
                if r.status_code == 200 and "ok" in r.text:
                    return True
        except Exception:
            pass
        time.sleep(3)
    return False


def _exec_workflow_in_container(
    workdir: Path,
    project_name: str,
    user_input: str,
    container_doc_paths: List[str],
) -> Tuple[bool, str, str]:
    """Run the vendored execute_workflow inside the web container.

    The script uploads each file via the vendored ParadigmClient, then
    calls execute_workflow(user_input, file_ids). Output is wrapped in
    markers so we can parse it out of gunicorn / app logging noise.
    """
    # Build the script as a single-quoted heredoc-safe payload.
    files_repr = json.dumps(container_doc_paths)
    user_input_repr = json.dumps(user_input)
    script = (
        "import asyncio, json, os, sys\n"
        "from workflow_package.combined import execute_workflow\n"
        "from workflow_package.paradigm_client import ParadigmClient\n"
        "\n"
        "async def main():\n"
        "    api_key = os.environ.get('PARADIGM_API_KEY') or os.environ.get('LIGHTON_API_KEY')\n"
        "    if not api_key:\n"
        "        raise RuntimeError('PARADIGM_API_KEY missing in container env')\n"
        "    client = ParadigmClient(api_key=api_key)\n"
        "    file_ids = []\n"
        f"    for path in {files_repr}:\n"
        "        with open(path, 'rb') as fh:\n"
        "            content = fh.read()\n"
        "        res = await client.upload_file(file_content=content, filename=os.path.basename(path))\n"
        "        fid = res.get('id') or res.get('file_id')\n"
        "        if fid is None:\n"
        "            raise RuntimeError(f'upload returned no id for {path}: {res}')\n"
        "        file_ids.append(int(fid))\n"
        "    if file_ids:\n"
        "        await asyncio.sleep(10)\n"
        f"    result = await execute_workflow({user_input_repr}, file_ids if file_ids else None)\n"
        "    try:\n"
        "        await client.close()\n"
        "    except Exception:\n"
        "        pass\n"
        "    print('===QA_RESULT_START===')\n"
        "    print(json.dumps(result, default=str))\n"
        "    print('===QA_RESULT_END===')\n"
        "\n"
        "asyncio.run(main())\n"
    )
    proc = _run(
        _compose(project_name, "exec", "-T", "web", "python", "-c", script),
        workdir,
        timeout=900,
    )
    return proc.returncode == 0, proc.stdout, proc.stderr


def _copy_inputs_to_container(
    workdir: Path,
    project_name: str,
    local_paths: List[Path],
) -> List[str]:
    """Copy each input file into /tmp/qa-inputs/ inside the web container.

    Returns the in-container paths for use by the exec script.
    """
    # Resolve the web service's container id once.
    ps = _run(_compose(project_name, "ps", "-q", "web"), workdir, timeout=30)
    container_id = (ps.stdout or "").strip().splitlines()[0] if ps.stdout else ""
    if not container_id:
        raise RuntimeError(
            "Could not find web container id. ps stderr={}".format(ps.stderr[:200])
        )

    _run(
        ["docker", "exec", container_id, "mkdir", "-p", "/tmp/qa-inputs"],
        workdir,
        timeout=30,
    )
    container_paths = []
    for p in local_paths:
        dst = "/tmp/qa-inputs/{}".format(p.name)
        cp = _run(
            ["docker", "cp", str(p), "{}:{}".format(container_id, dst)],
            workdir,
            timeout=120,
        )
        if cp.returncode != 0:
            raise RuntimeError("docker cp failed for {}: {}".format(p, cp.stderr[:200]))
        container_paths.append(dst)
    return container_paths


def _parse_result_markers(stdout: str) -> Optional[Any]:
    """Extract the JSON between ===QA_RESULT_START=== / ===QA_RESULT_END===."""
    start = stdout.find("===QA_RESULT_START===")
    end = stdout.find("===QA_RESULT_END===")
    if start == -1 or end == -1 or end < start:
        return None
    payload = stdout[start + len("===QA_RESULT_START===") : end].strip()
    try:
        return json.loads(payload)
    except json.JSONDecodeError:
        return None


async def run_docker(
    client: httpx.AsyncClient,
    base_url: str,
    test_config: Dict[str, Any],
    saved_workflow_id: Optional[str],
    doc_paths: List[str],
    user_input: str,
    keep_artifacts: bool = False,
) -> Dict[str, Any]:
    """Full export → docker compose up → exec → assert → teardown."""
    from .report import make_roundtrip_entry

    name = test_config["name"]
    start = time.time()
    details: Dict[str, Any] = {}

    if not saved_workflow_id:
        elapsed = time.time() - start
        return make_roundtrip_entry(
            "docker",
            "skipped",
            elapsed,
            "no saved_workflow_id available (hydrate roundtrip must precede docker, or autosave failed)",
            details,
        )

    paradigm_api_key = os.environ.get("LIGHTON_API_KEY") or os.environ.get(
        "PARADIGM_API_KEY"
    )
    if not paradigm_api_key:
        elapsed = time.time() - start
        return make_roundtrip_entry(
            "docker", "error", elapsed, "LIGHTON_API_KEY not in env", details
        )

    workdir: Optional[Path] = None
    project_name = ""
    teardown_required = False

    try:
        logger.info("[docker:%s] requesting export tarball", name)
        export_resp = await client.post(
            "{}/saved-workflows/{}/export-deployed-app".format(
                base_url, saved_workflow_id
            ),
            timeout=180.0,
        )
        export_resp.raise_for_status()
        tar_bytes = export_resp.content
        details["tarball_bytes"] = len(tar_bytes)

        short = saved_workflow_id[:8]
        workdir = Path(tempfile.mkdtemp(prefix="qa-docker-{}-".format(short)))
        tar_path = workdir / "deployed-app.tar.gz"
        tar_path.write_bytes(tar_bytes)

        logger.info("[docker:%s] extracting tarball to %s", name, workdir)
        with tarfile.open(tar_path, "r:gz") as tar:
            tar.extractall(workdir)

        # The arcname inside the tarball is the workflow slug, so the
        # actual project root is the only subdirectory left after extract.
        children = [p for p in workdir.iterdir() if p.is_dir() and p.name != "__MACOSX"]
        if not children:
            raise RuntimeError("tarball had no top-level directory")
        project_root = children[0]
        project_name = "qa{}".format(short.replace("-", "")).lower()[:20]
        details["project_dir"] = str(project_root)
        details["project_name"] = project_name

        host_port = _free_port()
        details["host_port"] = host_port

        _write_env_file(project_root / "docker-api.env", paradigm_api_key)
        _write_compose_override(project_root, host_port)

        logger.info(
            "[docker:%s] docker compose up -d --build (project=%s, port=%d)",
            name,
            project_name,
            host_port,
        )
        teardown_required = True
        up = _run(
            _compose(project_name, "up", "-d", "--build"),
            project_root,
            timeout=900,
        )
        if up.returncode != 0:
            details["compose_up_stderr"] = up.stderr[-2000:]
            elapsed = time.time() - start
            return make_roundtrip_entry(
                "docker",
                "failed",
                elapsed,
                "docker compose up failed: {}".format(up.stderr[-200:]),
                details,
            )

        logger.info("[docker:%s] waiting for /healthz on port %d", name, host_port)
        if not _wait_for_healthz(host_port, max_seconds=240):
            ps = _run(_compose(project_name, "ps"), project_root, timeout=30)
            details["ps_output"] = ps.stdout[-2000:]
            elapsed = time.time() - start
            return make_roundtrip_entry(
                "docker",
                "failed",
                elapsed,
                "/healthz did not return 200 within 240s",
                details,
            )

        local_input_paths = [_resolve_doc_path(p) for p in doc_paths]
        logger.info(
            "[docker:%s] copying %d input file(s) into container",
            name,
            len(local_input_paths),
        )
        container_paths = _copy_inputs_to_container(
            project_root, project_name, local_input_paths
        )

        logger.info("[docker:%s] invoking execute_workflow inside container", name)
        ok, stdout, stderr = _exec_workflow_in_container(
            project_root, project_name, user_input, container_paths
        )
        details["exec_stdout_tail"] = stdout[-2000:]
        details["exec_stderr_tail"] = stderr[-1500:]
        if not ok:
            elapsed = time.time() - start
            return make_roundtrip_entry(
                "docker",
                "failed",
                elapsed,
                "exec returned non-zero: {}".format(stderr[-200:]),
                details,
            )

        result = _parse_result_markers(stdout)
        if result is None:
            elapsed = time.time() - start
            return make_roundtrip_entry(
                "docker",
                "failed",
                elapsed,
                "exec succeeded but no parseable result block",
                details,
            )

        # Workflows return dicts whose final cell stores output under one of
        # several known keys; mirror web_gateway._extract_final_result loosely.
        final_text = ""
        if isinstance(result, dict):
            ctx = (
                result.get("context")
                if isinstance(result.get("context"), dict)
                else result
            )
            for key in (
                "final_result",
                "final_report",
                "report",
                "summary",
                "output",
                "result",
                "analysis",
            ):
                v = ctx.get(key) if isinstance(ctx, dict) else None
                if v:
                    final_text = v if isinstance(v, str) else json.dumps(v, default=str)
                    break
            if not final_text:
                final_text = json.dumps(result, default=str)[:500]
        else:
            final_text = str(result)

        details["result_preview"] = final_text[:300]
        elapsed = time.time() - start
        if final_text and final_text.lower() != "none":
            return make_roundtrip_entry("docker", "passed", elapsed, None, details)
        return make_roundtrip_entry(
            "docker",
            "failed",
            elapsed,
            "execute_workflow returned no extractable final output",
            details,
        )

    except Exception as e:
        elapsed = time.time() - start
        return make_roundtrip_entry("docker", "error", elapsed, str(e), details)

    finally:
        if teardown_required and workdir is not None and not keep_artifacts:
            try:
                project_root = Path(details.get("project_dir") or workdir)
                logger.info("[docker:%s] tearing down compose project", name)
                _run(
                    _compose(project_name, "down", "-v", "--remove-orphans"),
                    project_root,
                    timeout=180,
                )
            except Exception as down_err:
                logger.warning("[docker:%s] teardown failed: %s", name, down_err)
        if workdir is not None and not keep_artifacts:
            try:
                shutil.rmtree(workdir, ignore_errors=True)
            except Exception:
                pass
