"""Main FastAPI application for the Workflow Automation System."""

import asyncio
import functools
import hashlib
import io
import ipaddress
import logging
import json
import re
import secrets
import sys
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Literal, Optional, List, Dict, Any, Tuple
from fastapi import FastAPI, HTTPException, Request, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, Response, StreamingResponse
import uvicorn

from .config import settings, validate_startup_env
from .models import (
    WorkflowCreateRequest,
    ErrorResponse,
    FileUploadResponse,
    FileInfoResponse,
    WorkflowDescriptionEnhanceRequest,
    WorkflowDescriptionEnhanceResponse,
    CellBasedWorkflowResponse,
    CellBasedExecuteRequest,
    CellResponse,
    WorkflowPlanResponse,
    CellStatusEnum,
    CellFeedbackRequest,
    CellExecuteSingleRequest,
    ExecuteWithEvaluationRequest,
    SuccessCriteriaRequest,
    ParadigmAgent,
    DiscoveredTool,
    AgentDiscoveryResponse,
    AttachedFileRef,
    RunAndDeployRequest,
    RunAndDeployAck,
    DeployJobStatusResponse,
    SavedWorkflow,
    SavedWorkflowSummary,
    SavedWorkflowRenameRequest,
    HydrateRequest,
    HydrateResponse,
    HydrateWarning,
    BugReportRequest,
    BugReportResponse,
    BuildAck,
)
from .storage import db as storage_db
from .storage import saved_workflows as saved_workflows_store
from .workflow.core.enhancer import WorkflowEnhancer
from .workflow.core.executor import workflow_executor
from .workflow.description_input import (
    DescriptionDocumentError,
    build_enhancer_content,
)
from .workflow.models import Workflow, CellStatus, WorkflowPlan, WorkflowCell
from .workflow.cell.planner import WorkflowPlanner
from .workflow.cell.executor import CellExecutor
from .workflow.mcp_gateway import mcp_gateway
from .workflow.web_gateway import web_gateway
from .workflow.fixtures import save_fixture
from .workflow.deploy_jobs import DeployJob, deploy_job_store
from .paradigm_client import ParadigmClient
from .clients.gitlab import GitLabClient, GitLabError
from .workflow.bug_report.rate_limit import RateLimiter, RateLimited
from .workflow.bug_report.redact import redact, redact_and_cap
from .workflow.bug_report.render import render_issue_body, render_issue_title
from .workflow.bug_report.snapshot import workflow_state_snapshot
from .workflow.bug_report.version import APP_VERSION

logging.basicConfig(level=logging.INFO if settings.debug else logging.WARNING)
logger = logging.getLogger(__name__)

# Maps workflow_id -> {"cancelled": bool, "started_at": datetime, "status": str}
active_executions: Dict[str, Dict[str, Any]] = {}


def is_execution_cancelled(workflow_id: str) -> bool:
    """Check if execution for a workflow has been cancelled."""
    state = active_executions.get(workflow_id)
    return state.get("cancelled", False) if state else False


def mark_execution_started(workflow_id: str):
    """Mark a workflow execution as started."""
    active_executions[workflow_id] = {
        "cancelled": False,
        "started_at": datetime.utcnow(),
        "status": "running",
    }


def mark_execution_cancelled(workflow_id: str):
    """Mark a workflow execution as cancelled."""
    if workflow_id in active_executions:
        active_executions[workflow_id]["cancelled"] = True
        active_executions[workflow_id]["status"] = "cancelled"


def mark_execution_completed(workflow_id: str):
    """Mark a workflow execution as completed and clean up."""
    if workflow_id in active_executions:
        del active_executions[workflow_id]
    else:
        # A phantom release means we ran mark_execution_completed without a
        # matching mark_execution_started — either a double-release in the
        # finally, or a lifecycle wiring bug. Log so it's visible instead of
        # silently no-opping; fail-loud per CLAUDE.md.
        logger.warning(
            "mark_execution_completed called for unknown workflow_id=%s "
            "(no active execution registered)",
            workflow_id,
        )


def get_execution_status(workflow_id: str) -> Optional[Dict[str, Any]]:
    """Get the current execution status for a workflow."""
    return active_executions.get(workflow_id)


def _make_bug_report_limiter() -> RateLimiter:
    """Five reports per Paradigm-API-key per hour."""
    return RateLimiter(max_calls=5, window_seconds=3600)


_bug_report_rate_limiter = _make_bug_report_limiter()


def _make_build_limiter() -> RateLimiter:
    """Five end-to-end builds per (api_key_hash, client_ip) per hour.

    B4: the route runs Enhance -> Plan -> Upload -> Execute, every step of
    which costs Anthropic tokens, Paradigm uploads, and cell-execution
    time. Spec §9 deliberately omits idempotency, so the rate limiter is
    the only replay defense. The key is (api_key_hash, ip) so a stolen key
    is bounded per source and a shared-NAT corporate IP doesn't trip on
    one honest caller's quota. Window matches bug_report's 5/hour cadence.

    Single-worker only: this limiter is a per-process dict, so under
    ``uvicorn --workers N`` the effective ceiling is ``5 * N``/hour. The
    deployed Docker image runs single-worker today; multi-worker
    deployments must swap this for a shared-Redis backend or live with
    the looser bound.

    ``_client_ip`` is gated by ``WB_TRUSTED_PROXY_CIDRS`` so X-Forwarded-For
    is honored only when the request actually arrived through a configured
    reverse proxy; otherwise the IP dimension would be attacker-spoofable
    and defeat the per-source bound above.
    """
    return RateLimiter(max_calls=5, window_seconds=3600)


_build_rate_limiter = _make_build_limiter()


@functools.lru_cache(maxsize=1)
def _parse_trusted_proxies(
    raw: str,
) -> Tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """Parse ``WB_TRUSTED_PROXY_CIDRS`` once at first use.

    Cached because every request that consults ``_client_ip`` would otherwise
    re-parse the same string. ``lru_cache`` keyed on the literal env value
    means a test that monkeypatches the setting still gets the new list (cache
    miss on the new key).
    """
    out: List[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            out.append(ipaddress.ip_network(chunk, strict=False))
        except ValueError:
            logger.warning(
                "WB_TRUSTED_PROXY_CIDRS contains invalid entry %r — ignored", chunk
            )
    return tuple(out)


def _client_ip(request: Request) -> str:
    """Best-effort client-IP extraction for rate-limit keying.

    Honors ``X-Forwarded-For`` only when the immediate ASGI peer is inside
    ``WB_TRUSTED_PROXY_CIDRS`` — i.e. the request actually came through a
    reverse proxy we configured. Falls back to the raw ASGI peer otherwise,
    so an attacker hitting an internet-facing uvicorn can't rotate the IP
    dimension of the rate-limit bucket by forging the header.

    Not for auth — only as one input into the rate-limit hash.
    """
    peer = (request.client.host if request.client else "") or ""
    fwd = request.headers.get("X-Forwarded-For")
    if fwd and peer and _peer_is_trusted_proxy(peer):
        first = fwd.split(",")[0].strip()
        if first:
            return first
    return peer or "unknown"


def _peer_is_trusted_proxy(peer: str) -> bool:
    """Return True if ``peer`` IP literal falls inside any trusted-proxy CIDR.

    Dual-stack hosts hand the peer back as an IPv4-mapped IPv6 address
    (``::ffff:10.0.0.1``) even for genuinely IPv4 callers, which never
    matches an IPv4 CIDR like ``10.0.0.0/8`` — falling closed there would
    silently strip XFF on legitimately proxied requests. Unmap before the
    containment check so operators can write the obvious CIDR.
    """
    networks = _parse_trusted_proxies(settings.wb_trusted_proxy_cidrs)
    if not networks:
        return False
    try:
        ip = ipaddress.ip_address(peer)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return any(ip in net for net in networks)


def validate_anthropic_api_key():
    """Validate that Anthropic API key is available, raising 503 if missing."""
    if not settings.anthropic_api_key:
        raise HTTPException(
            status_code=503,
            detail="Anthropic API key not configured. Please set ANTHROPIC_API_KEY environment variable.",
        )
    return True


def get_paradigm_api_key(request: Request) -> str:
    """Extract Paradigm API key from header, query param, or server .env fallback."""
    api_key = (
        request.headers.get("X-Paradigm-Api-Key")
        or request.query_params.get("api_key")
        or settings.lighton_api_key
    )
    if not api_key:
        raise HTTPException(
            status_code=401,
            detail="Paradigm API key required. Please enter your API key in the settings bar.",
        )
    return api_key


def get_paradigm_api_key_explicit(request: Request) -> str:
    """Strict variant of get_paradigm_api_key: refuses the server .env fallback.

    For externally-callable endpoints (``/workflows/build``, ``/run-and-deploy``)
    the .env fallback is dangerous: a network caller could submit a free-form
    workflow description whose generated cell code is then ``exec()``-ed inside
    the WB worker with the server's stored key. Requiring the caller to supply
    their own key keeps the LLM-code-gen + exec chain gated on something the
    caller actually possesses.

    Header-only: ``?api_key=...`` is intentionally NOT accepted on the strict
    variant because URLs end up in uvicorn access logs, reverse-proxy logs,
    browser history, and Referer headers — defeating the whole point of
    gating these routes on caller-supplied credentials.
    """
    api_key = request.headers.get("X-Paradigm-Api-Key")
    if not api_key:
        raise HTTPException(
            status_code=401,
            detail=(
                "Paradigm API key required. Provide X-Paradigm-Api-Key header. "
                "The server's stored key is not used for this endpoint, and "
                "?api_key= is not accepted (it leaks to logs/history/referer)."
            ),
        )
    return api_key


# ============================================================================
# Tool Discovery Cache
# ============================================================================

# In-memory cache: {api_key_hash: {"data": AgentDiscoveryResponse, "timestamp": float}}
_discovery_cache: Dict[str, Dict[str, Any]] = {}
DISCOVERY_CACHE_TTL = 3600  # 1 hour


def _cache_key(api_key: str) -> str:
    """Generate a short hash key for caching by API key."""
    return hashlib.sha256(api_key.encode()).hexdigest()[:16]


def get_cached_discovery(api_key: str) -> Optional[AgentDiscoveryResponse]:
    """Get cached discovery data for an API key, or None if expired/missing."""
    key = _cache_key(api_key)
    cached = _discovery_cache.get(key)
    if cached and (time.time() - cached["timestamp"]) < DISCOVERY_CACHE_TTL:
        return cached["data"]
    return None


def compute_paradigm_tools_hash(
    discovery: Optional[AgentDiscoveryResponse],
) -> Optional[str]:
    """Compute a stable hash over the discovered Paradigm tool surface.

    Used by the hydrate endpoint (MR #5) to detect SDK / agent drift since the
    saved workflow was originally created — a rename or removed tool shifts the
    hash, prompting a 409 unless the caller passes ``force=true``.

    The hash is order-independent (tools are sorted) and only covers the names +
    the small set of fields that determine call-site shape (``type``,
    ``require_document``, ``mcp_server_name``). Description text is intentionally
    excluded so a documentation tweak doesn't invalidate every saved workflow.
    Returns ``None`` when ``discovery`` is missing so callers can fall through to
    the legacy / unhashed path.
    """
    if discovery is None:
        return None

    def _tool_signature(tool: DiscoveredTool) -> Dict[str, Any]:
        return {
            "name": tool.name,
            "type": tool.type,
            "require_document": tool.require_document,
            "mcp_server_name": tool.mcp_server_name,
        }

    payload = {
        "native": sorted(
            (_tool_signature(t) for t in discovery.native_tools),
            key=lambda d: d["name"] or "",
        ),
        "mcp": sorted(
            (_tool_signature(t) for t in discovery.mcp_tools),
            key=lambda d: d["name"] or "",
        ),
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _get_fallback_tools() -> AgentDiscoveryResponse:
    """Return hardcoded fallback tools when discovery fails."""
    response = AgentDiscoveryResponse(
        agents=[],
        native_tools=[
            DiscoveredTool(
                name="agent_query",
                type="native",
                description="AI document queries with multi-turn reasoning",
            ),
            DiscoveredTool(
                name="get_file_chunks",
                type="native",
                description="Raw text extraction from documents",
            ),
            DiscoveredTool(
                name="wait_for_embedding",
                type="native",
                description="Wait for file indexing after upload",
            ),
            DiscoveredTool(
                name="upload_file",
                type="native",
                description="Upload new files to Paradigm",
            ),
        ],
        mcp_tools=[],
    )
    response.paradigm_tools_hash = compute_paradigm_tools_hash(response)
    return response


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Validate env at uvicorn boot, not at module import. TestClient also fires
    # the lifespan, so guard against pytest — the test-unit CI lane runs
    # without ANTHROPIC_API_KEY by design, and the validator's purpose is the
    # `docker logs` operator UX, not gating tests.
    if "pytest" not in sys.modules:
        validate_startup_env(settings)
    yield
    # Shutdown: close the module-level paradigm_client singleton so its
    # lazily-created aiohttp.ClientSession doesn't outlive the event loop
    # (issue #28B — produces an ``Unclosed client session`` line per worker).
    # Lives here rather than in an ``@app.on_event("shutdown")`` handler
    # because FastAPI silently ignores on_event when ``lifespan=`` is set,
    # and Starlette 0.50+ stops firing on_event from TestClient regardless.
    from . import paradigm_client as _pc_module

    pc = getattr(_pc_module, "paradigm_client", None)
    if pc is not None:
        await pc.close()


app = FastAPI(
    title="Workflow Automation API",
    description="API for creating and executing automated workflows using AI",
    version="1.0.0",
    debug=settings.debug,
    lifespan=lifespan,
)


from fastapi import APIRouter

api_router = APIRouter()

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "null",  # Allow file:// protocol for local HTML testing
        # Local dev — backend serves both UI and API on :8000. Both the
        # localhost and 127.0.0.1 variants must be present, otherwise a
        # browser opening one and fetching the other gets blocked even
        # though they resolve to the same machine.
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        # Separate-frontend dev (e.g. Vite/Next on :3000 hitting backend on :8000).
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "https://scaffold-ai-test2.vercel.app",  # Production frontend
        "https://scaffold-ai-test2-milo-rignells-projects.vercel.app",
        "https://scaffold-ai-test2-fi4dvy1xl-milo-rignells-projects.vercel.app",
        "https://scaffold-ai-test2-tawny.vercel.app",
        "https://scaffold-ai-test2-git-main-milo-rignells-projects.vercel.app/",
    ],
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=[
        "Content-Type",
        "X-Paradigm-Api-Key",
        "Authorization",
        "X-Disable-Autosave",
    ],
)


@app.get("/", response_class=HTMLResponse, tags=["Frontend"])
async def serve_frontend():
    """Serve the frontend HTML page with no-cache headers."""
    try:
        with open("index.html", "r", encoding="utf-8") as f:
            content = f.read()
        return HTMLResponse(
            content=content,
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "Expires": "0",
            },
        )
    except FileNotFoundError:
        return {
            "message": "Workflow Automation API",
            "version": "1.0.0",
            "status": "healthy",
            "timestamp": datetime.utcnow().isoformat(),
            "note": "Frontend file not found - API only mode",
        }


@app.get("/lighton-logo.png", tags=["Static"])
async def serve_logo():
    """Serve the LightOn logo image."""
    try:
        with open("lighton-logo.png", "rb") as f:
            image_data = f.read()
        return Response(content=image_data, media_type="image/png")
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Logo not found")


@app.get("/health", tags=["Health"])
async def health_check():
    """Health check endpoint for monitoring."""
    return {
        "message": "Workflow Automation API",
        "version": "1.0.0",
        "status": "healthy",
        "timestamp": datetime.utcnow().isoformat(),
    }


# ============================================================================
# Agent & Tool Discovery Endpoints
# ============================================================================


@api_router.get(
    "/agents/discover", response_model=AgentDiscoveryResponse, tags=["Discovery"]
)
async def discover_agents_and_tools(raw_request: Request):
    """Discover available Paradigm agents and their tools for the current API key."""
    api_key = get_paradigm_api_key(raw_request)

    # Check cache first
    cached = get_cached_discovery(api_key)
    if cached:
        return cached

    client = ParadigmClient(api_key=api_key)
    try:
        discovery = await client.discover_all()

        # Build response
        agents = []
        all_native_tools = []
        all_mcp_tools = []
        seen_native = set()
        seen_mcp = set()

        for agent_data in discovery.get("agents", []):
            agents.append(
                ParadigmAgent(
                    id=agent_data.get("id", 0),
                    name=agent_data.get("name", "Unknown"),
                    description=agent_data.get("description"),
                    is_default=agent_data.get("is_default", False),
                )
            )

        # Collect tools from all agents
        for agent_id, tools_data in discovery.get("tools_by_agent", {}).items():
            for tool in tools_data.get("native", []):
                tool_name = tool.get("name", "")
                if tool_name and tool_name not in seen_native:
                    seen_native.add(tool_name)
                    all_native_tools.append(
                        DiscoveredTool(
                            name=tool_name,
                            type="native",
                            description=tool.get("description", ""),
                            require_document=tool.get("require_document"),
                            accepted_file_types=tool.get("accepted_file_types") or [],
                        )
                    )

            for mcp_server in tools_data.get("mcp_servers", []):
                server_name = mcp_server.get("name", "")
                if server_name and server_name not in seen_mcp:
                    seen_mcp.add(server_name)
                    all_mcp_tools.append(
                        DiscoveredTool(
                            name=server_name,
                            type="mcp",
                            description=mcp_server.get("description", ""),
                            mcp_server_name=server_name,
                        )
                    )

        response = AgentDiscoveryResponse(
            agents=agents, native_tools=all_native_tools, mcp_tools=all_mcp_tools
        )
        # Hash the just-built tool surface so the client can echo it on
        # /saved-workflows/{id}/hydrate and the server can detect drift.
        response.paradigm_tools_hash = compute_paradigm_tools_hash(response)

        # Cache the result
        _discovery_cache[_cache_key(api_key)] = {
            "data": response,
            "timestamp": time.time(),
        }

        return response

    except Exception as e:
        logger.error("Agent discovery failed: {}".format(str(e)))
        return _get_fallback_tools()
    finally:
        await client.close()


@api_router.get("/agents/{agent_id}/tools", tags=["Discovery"])
async def get_agent_tools(agent_id: int, raw_request: Request):
    """Get the tools available to a specific Paradigm agent."""
    api_key = get_paradigm_api_key(raw_request)

    client = ParadigmClient(api_key=api_key)
    try:
        tools_data = await client.get_agent_tools(agent_id)

        native_tools = [
            DiscoveredTool(
                name=t.get("name", ""),
                type="native",
                description=t.get("description", ""),
                require_document=t.get("require_document"),
                accepted_file_types=t.get("accepted_file_types") or [],
            )
            for t in tools_data.get("native", [])
        ]

        mcp_tools = [
            DiscoveredTool(
                name=s.get("name", ""),
                type="mcp",
                description=s.get("description", ""),
                mcp_server_name=s.get("name", ""),
            )
            for s in tools_data.get("mcp_servers", [])
        ]

        return {"native_tools": native_tools, "mcp_tools": mcp_tools}

    except Exception as e:
        logger.error("Agent tools fetch failed: {}".format(str(e)))
        raise HTTPException(
            status_code=500, detail="Failed to fetch agent tools: {}".format(str(e))
        )
    finally:
        await client.close()


# ============================================================================
# Workflow Endpoints
# ============================================================================


@api_router.post(
    "/workflows/enhance-description",
    response_model=WorkflowDescriptionEnhanceResponse,
    tags=["Workflows"],
)
async def enhance_workflow_description(
    request: WorkflowDescriptionEnhanceRequest, raw_request: Request
):
    """Enhance a raw workflow description into a detailed specification using Claude.

    The description may arrive as typed text or as an uploaded document (PDF,
    Word, txt, md); both are turned into the enhancer's message content by
    ``build_enhancer_content`` so a PDF/Word document is read natively by Claude.
    """
    validate_anthropic_api_key()

    try:
        if request.description_document is not None:
            logger.info(
                "Enhancing workflow description from document: {}".format(
                    request.description_document.filename
                )
            )
        else:
            logger.info(
                "Enhancing workflow description: {}...".format(
                    request.description[:100]
                )
            )

        try:
            user_content = build_enhancer_content(
                request.description, request.description_document
            )
        except DescriptionDocumentError as doc_err:
            raise HTTPException(status_code=doc_err.status_code, detail=doc_err.detail)

        # Get discovered tools for the enhancer (if available)
        available_tools = None
        try:
            api_key = get_paradigm_api_key(raw_request)
            available_tools = get_cached_discovery(api_key)
        except Exception:
            pass

        from .clients import create_anthropic_client

        enhancer = WorkflowEnhancer(create_anthropic_client())
        result = await enhancer.enhance_workflow_description(
            user_content,
            output_example=request.output_example,
            available_tools=available_tools,
        )

        logger.info("Workflow description enhanced successfully")

        return WorkflowDescriptionEnhanceResponse(
            enhanced_description=result["enhanced_description"],
            questions=result["questions"],
            warnings=result["warnings"],
        )

    except HTTPException:
        # Deliberate client errors (e.g. an unsupported/invalid description
        # document, 400/413/422) must keep their status — not be masked as 500
        # by the catch-all below.
        raise
    except Exception as e:
        logger.error("Failed to enhance workflow description: {}".format(str(e)))
        raise HTTPException(
            status_code=500,
            detail="Failed to enhance workflow description: {}".format(str(e)),
        )


@api_router.post(
    "/workflows-cell-based",
    response_model=CellBasedWorkflowResponse,
    tags=["Cell-Based Workflows"],
)
async def create_cell_based_workflow(
    request: WorkflowCreateRequest, raw_request: Request
):
    """Create a new cell-based workflow with a step-by-step execution plan."""
    validate_anthropic_api_key()

    try:
        logger.info(
            "Creating cell-based workflow: {}...".format(request.description[:100])
        )

        # Get discovered tools for the planner (if available)
        available_tools = None
        try:
            api_key = get_paradigm_api_key(raw_request)
            cached = get_cached_discovery(api_key)
            if cached:
                available_tools = cached
        except Exception:
            pass  # No API key or no cache — planner will use hardcoded tools

        planner = WorkflowPlanner()
        plan = await planner.create_plan(
            description=request.description,
            context=request.context,
            output_example=request.output_example,
            available_tools=available_tools,
        )

        # Store output_example in context for later use in evaluation
        workflow_context = request.context or {}
        if request.output_example:
            workflow_context["output_example"] = request.output_example

        workflow_name = request.name
        if not workflow_name:
            # Prefer the planner-generated title — it's a clean, action-oriented
            # name produced as part of the existing tool_use call (effectively
            # zero extra cost). Fall back to a description-truncation only when
            # the planner couldn't produce a title.
            if plan.title:
                workflow_name = plan.title
            else:
                desc = request.description.strip()
                for sep in [".", "\n", "!"]:
                    first_sentence = desc.split(sep)[0].strip()
                    if len(first_sentence) < len(desc):
                        desc = first_sentence
                        break
                workflow_name = desc[:60].rstrip(" .,;:!-")

        workflow = Workflow(
            name=workflow_name,
            description=request.description,
            status="ready",
            context=workflow_context,
        )

        plan.workflow_id = workflow.id
        for cell in plan.cells:
            cell.workflow_id = workflow.id

        workflow_executor.store_workflow(workflow)
        workflow_executor.store_workflow_plan(workflow.id, plan)

        logger.info(
            "Cell-based workflow created: {} with {} cells".format(
                workflow.id, len(plan.cells)
            )
        )

        cells_response = [
            CellResponse(
                id=cell.id,
                step_number=cell.step_number,
                name=cell.name,
                description=cell.description,
                layer=cell.layer,
                sublayer_index=cell.sublayer_index,
                display_step=cell.get_display_step(),
                depends_on=cell.depends_on,
                status=CellStatusEnum(cell.status.value),
                inputs_required=cell.inputs_required,
                outputs_produced=cell.outputs_produced,
                paradigm_tools_used=cell.paradigm_tools_used,
                generated_code=cell.generated_code,
                code_description=cell.code_description,
                success_criteria=cell.success_criteria,
                output=cell.output,
                output_variables=cell.output_variables,
                execution_time=cell.execution_time,
                executed_at=cell.executed_at,
                error=cell.error,
                evaluation_score=cell.evaluation_score,
                evaluation_attempts=cell.evaluation_attempts,
            )
            for cell in plan.cells
        ]

        plan_response = WorkflowPlanResponse(
            id=plan.id,
            total_cells=len(plan.cells),
            total_layers=plan.get_max_layer(),
            is_parallel=plan.is_parallel_workflow(),
            cells=cells_response,
            shared_context_schema=plan.shared_context_schema,
            status=plan.status,
        )

        return CellBasedWorkflowResponse(
            id=workflow.id,
            name=workflow.name,
            description=workflow.description,
            status=workflow.status,
            execution_mode="cell_based",
            plan=plan_response,
            cells=cells_response,
            generated_code=None,
            created_at=workflow.created_at,
            updated_at=workflow.updated_at,
            error=workflow.error,
        )

    except Exception as e:
        logger.error("Failed to create cell-based workflow: {}".format(str(e)))
        raise HTTPException(
            status_code=500,
            detail="Failed to create cell-based workflow: {}".format(str(e)),
        )


@api_router.post(
    "/workflows/{workflow_id}/execute-stream", tags=["Cell-Based Workflows"]
)
async def execute_workflow_stream(
    workflow_id: str, request: CellBasedExecuteRequest, raw_request: Request
):
    """Execute a cell-based workflow with real-time SSE streaming of results."""
    validate_anthropic_api_key()
    api_key = get_paradigm_api_key(raw_request)
    autosave_disabled = _autosave_disabled(raw_request)

    # Reject duplicate consumers atomically. The check + mark pair happens
    # synchronously inside this handler, before the StreamingResponse is
    # returned, so two concurrent requests cannot both pass the gate.
    existing = get_execution_status(workflow_id)
    if existing and existing.get("status") == "running":
        raise HTTPException(
            status_code=409,
            detail=(
                f"Workflow {workflow_id} is already being executed by another "
                "consumer. Wait for the existing execution to finish before "
                "starting a new one."
            ),
        )
    mark_execution_started(workflow_id)

    async def event_generator():
        try:
            workflow = workflow_executor.get_workflow(workflow_id)
            if not workflow:
                yield "data: {}\n\n".format(
                    json.dumps(
                        {
                            "type": "error",
                            "error": "Workflow not found: {}".format(workflow_id),
                        }
                    )
                )
                return

            plan = workflow_executor.get_workflow_plan(workflow_id)
            if not plan:
                yield "data: {}\n\n".format(
                    json.dumps(
                        {
                            "type": "error",
                            "error": "Workflow plan not found. This may be a monolithic workflow.",
                        }
                    )
                )
                return

            is_parallel = plan.is_parallel_workflow()

            logger.info(
                "Starting {} execution for workflow: {} ({} layers, {} cells)".format(
                    "PARALLEL" if is_parallel else "sequential",
                    workflow_id,
                    plan.get_max_layer(),
                    len(plan.cells),
                )
            )

            # Pass agent_id and discovered tools to executor
            agent_id = raw_request.query_params.get(
                "agent_id"
            ) or raw_request.headers.get("X-Paradigm-Agent-Id")
            cached_tools = get_cached_discovery(api_key)
            executor = CellExecutor(
                paradigm_api_key=api_key,
                agent_id=int(agent_id) if agent_id else None,
                available_tools=cached_tools,
            )

            if is_parallel:
                async for event in executor.execute_workflow_parallel(
                    plan=plan,
                    user_input=request.user_input,
                    attached_file_ids=request.attached_file_ids,
                    workflow_description=workflow.description,
                ):
                    yield "data: {}\n\n".format(json.dumps(event))
            else:
                async for event in executor.execute_workflow_stepwise(
                    plan=plan,
                    user_input=request.user_input,
                    attached_file_ids=request.attached_file_ids,
                    workflow_description=workflow.description,
                ):
                    yield "data: {}\n\n".format(json.dumps(event))

            # Snapshot the post-execution plan (with per-cell timings, scores,
            # and output_variables now populated) as the optimizer baseline.
            # Tag it with the user_input + file_ids that produced this run so
            # the package generator can ship a reproducible fixture set.
            # Best-effort: a persistence failure here must not affect the user.
            try:
                plan.baseline_user_input = request.user_input
                plan.baseline_attached_file_ids = list(request.attached_file_ids or [])
                workflow_executor.store_workflow_plan_baseline(workflow_id, plan)
            except Exception as snapshot_err:
                logger.warning(
                    "Failed to snapshot baseline plan for %s: %s",
                    workflow_id,
                    snapshot_err,
                )

            # Auto-save: persist the run as a saved workflow. Skipped when the
            # eval runner sets X-Disable-Autosave so eval runs don't fill the
            # dev DB with throwaway rows.
            if not autosave_disabled:
                _autosave_workflow(
                    workflow_id=workflow_id,
                    loaded_saved_workflow_id=request.loaded_saved_workflow_id,
                    attached_files=request.attached_files,
                    fallback_attached_file_ids=request.attached_file_ids,
                    paradigm_tools_hash=compute_paradigm_tools_hash(cached_tools),
                )

        except Exception as e:
            logger.error("Streaming execution error: {}".format(str(e)))
            yield "data: {}\n\n".format(json.dumps({"type": "error", "error": str(e)}))
        finally:
            # Release the slot whether we exited cleanly, errored, or the
            # client disconnected mid-stream. Without this, a single failed
            # run would permanently block re-execution of the workflow id.
            mark_execution_completed(workflow_id)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "Access-Control-Allow-Origin": "*",
            "X-Accel-Buffering": "no",  # Disable nginx buffering
        },
    )


@api_router.post(
    "/workflows/{workflow_id}/execute-parallel", tags=["Cell-Based Workflows"]
)
async def execute_workflow_parallel(
    workflow_id: str, request: CellBasedExecuteRequest, raw_request: Request
):
    """Execute a cell-based workflow with layer-based parallelization via SSE."""
    validate_anthropic_api_key()
    api_key = get_paradigm_api_key(raw_request)

    async def event_generator():
        try:
            workflow = workflow_executor.get_workflow(workflow_id)
            if not workflow:
                yield "data: {}\n\n".format(
                    json.dumps(
                        {
                            "type": "error",
                            "error": "Workflow not found: {}".format(workflow_id),
                        }
                    )
                )
                return

            plan = workflow_executor.get_workflow_plan(workflow_id)
            if not plan:
                yield "data: {}\n\n".format(
                    json.dumps(
                        {
                            "type": "error",
                            "error": "Workflow plan not found. This may be a monolithic workflow.",
                        }
                    )
                )
                return

            is_parallel = plan.is_parallel_workflow()

            logger.info(
                "Starting {} execution for workflow: {} ({} layers, {} cells)".format(
                    "parallel" if is_parallel else "sequential",
                    workflow_id,
                    plan.get_max_layer(),
                    len(plan.cells),
                )
            )

            # Pass agent_id and discovered tools to executor
            agent_id = raw_request.query_params.get(
                "agent_id"
            ) or raw_request.headers.get("X-Paradigm-Agent-Id")
            cached_tools = get_cached_discovery(api_key)
            executor = CellExecutor(
                paradigm_api_key=api_key,
                agent_id=int(agent_id) if agent_id else None,
                available_tools=cached_tools,
            )

            if is_parallel:
                async for event in executor.execute_workflow_parallel(
                    plan=plan,
                    user_input=request.user_input,
                    attached_file_ids=request.attached_file_ids,
                    workflow_description=workflow.description,
                ):
                    yield "data: {}\n\n".format(json.dumps(event))
            else:
                async for event in executor.execute_workflow_stepwise(
                    plan=plan,
                    user_input=request.user_input,
                    attached_file_ids=request.attached_file_ids,
                    workflow_description=workflow.description,
                ):
                    yield "data: {}\n\n".format(json.dumps(event))

        except Exception as e:
            logger.error("Parallel execution error: {}".format(str(e)))
            yield "data: {}\n\n".format(json.dumps({"type": "error", "error": str(e)}))

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "Access-Control-Allow-Origin": "*",
            "X-Accel-Buffering": "no",  # Disable nginx buffering
        },
    )


@api_router.post(
    "/workflows/{workflow_id}/execute-with-evaluation", tags=["Cell-Based Workflows"]
)
async def execute_workflow_with_evaluation(
    workflow_id: str, request: ExecuteWithEvaluationRequest, raw_request: Request
):
    """Execute a workflow with LLM-as-judge evaluation using smoke test + retry approach."""
    validate_anthropic_api_key()
    api_key = get_paradigm_api_key(raw_request)
    autosave_disabled = _autosave_disabled(raw_request)

    async def event_generator():
        try:
            workflow = workflow_executor.get_workflow(workflow_id)
            if not workflow:
                yield "data: {}\n\n".format(
                    json.dumps(
                        {
                            "type": "error",
                            "error": "Workflow not found: {}".format(workflow_id),
                        }
                    )
                )
                return

            plan = workflow_executor.get_workflow_plan(workflow_id)
            if not plan:
                yield "data: {}\n\n".format(
                    json.dumps(
                        {
                            "type": "error",
                            "error": "Workflow plan not found. This may be a monolithic workflow.",
                        }
                    )
                )
                return

            logger.info(
                "Starting execution with evaluation for workflow: {} with {} examples".format(
                    workflow_id, len(request.examples)
                )
            )

            mark_execution_started(workflow_id)

            examples = [
                {
                    "id": example.id or "example_{}".format(i),
                    "user_input": example.user_input,
                    "attached_file_ids": example.attached_file_ids or [],
                }
                for i, example in enumerate(request.examples)
            ]

            # Pass agent_id and discovered tools to executor
            agent_id = raw_request.query_params.get(
                "agent_id"
            ) or raw_request.headers.get("X-Paradigm-Agent-Id")
            cached_tools = get_cached_discovery(api_key)
            executor = CellExecutor(
                paradigm_api_key=api_key,
                agent_id=int(agent_id) if agent_id else None,
                available_tools=cached_tools,
            )
            async for event in executor.execute_workflow_with_evaluation(
                plan=plan, examples=examples, workflow_description=workflow.description
            ):
                if is_execution_cancelled(workflow_id):
                    yield "data: {}\n\n".format(
                        json.dumps(
                            {
                                "type": "workflow_stopped",
                                "message": "Execution stopped by user",
                                "timestamp": datetime.utcnow().isoformat(),
                            }
                        )
                    )
                    mark_execution_completed(workflow_id)
                    return

                yield "data: {}\n\n".format(json.dumps(event))

                if event.get("type") in ["workflow_completed", "workflow_failed"]:
                    mark_execution_completed(workflow_id)

            # Snapshot the post-execution plan as the optimizer baseline. Mirrors
            # the same logic in /execute-stream — without it, "Run All" (which
            # hits this endpoint) leaves the workflow without a baseline_plan and
            # the downloaded ZIP falls back to the legacy layout (no manifest,
            # no fixtures). Use the first example's input + file_ids as the
            # canonical baseline; the optimizer optimizes against one input set.
            # Best-effort: a persistence failure here must not affect the user.
            fallback_file_ids = []
            if examples:
                try:
                    first = examples[0]
                    plan.baseline_user_input = first["user_input"]
                    plan.baseline_attached_file_ids = list(
                        first["attached_file_ids"] or []
                    )
                    fallback_file_ids = list(first["attached_file_ids"] or [])
                    workflow_executor.store_workflow_plan_baseline(workflow_id, plan)
                except Exception as snapshot_err:
                    logger.warning(
                        "Failed to snapshot baseline plan for %s: %s",
                        workflow_id,
                        snapshot_err,
                    )

            # Auto-save: persist successful Run All as a saved workflow.
            # Same gating as /execute-stream — skipped under X-Disable-Autosave.
            if not autosave_disabled:
                _autosave_workflow(
                    workflow_id=workflow_id,
                    loaded_saved_workflow_id=request.loaded_saved_workflow_id,
                    attached_files=request.attached_files,
                    fallback_attached_file_ids=fallback_file_ids,
                    paradigm_tools_hash=compute_paradigm_tools_hash(cached_tools),
                )

        except Exception as e:
            logger.error("Execution with evaluation error: {}".format(str(e)))
            mark_execution_completed(workflow_id)
            yield "data: {}\n\n".format(json.dumps({"type": "error", "error": str(e)}))

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "Access-Control-Allow-Origin": "*",
            "X-Accel-Buffering": "no",  # Disable nginx buffering
        },
    )


@api_router.post("/workflows/{workflow_id}/stop", tags=["Cell-Based Workflows"])
async def stop_workflow_execution(workflow_id: str):
    """Stop an in-progress workflow execution after the current cell completes."""
    execution_state = get_execution_status(workflow_id)

    if not execution_state:
        return {
            "success": False,
            "message": "No active execution found for this workflow",
            "workflow_id": workflow_id,
        }

    if execution_state.get("cancelled"):
        return {
            "success": True,
            "message": "Execution already cancelled",
            "workflow_id": workflow_id,
        }

    mark_execution_cancelled(workflow_id)
    logger.info(f"Execution cancelled for workflow: {workflow_id}")

    return {
        "success": True,
        "message": "Execution will stop after current cell completes",
        "workflow_id": workflow_id,
    }


# Serializes the check-and-insert in /run-and-deploy so two near-simultaneous
# triggers for the same workflow cannot both pass the idempotency check and
# spawn duplicate background tasks. The lock is held only across the cheap
# store read + write; the actual execution runs detached.
#
# Note: this map is per-process. A multi-worker uvicorn deployment would need a
# Redis-backed lock (e.g. SET NX EX) to coalesce triggers across workers; for
# the current single-worker target (Render free tier) the in-process lock is
# sufficient and the Redis-mirrored job store still gives cross-worker poll
# consistency for the read side.
_run_and_deploy_locks: Dict[str, asyncio.Lock] = {}
_run_and_deploy_locks_guard = asyncio.Lock()


async def _get_run_and_deploy_lock(workflow_id: str) -> asyncio.Lock:
    """Return a per-workflow asyncio.Lock, creating one on first use.

    The guard lock around the dict access prevents two concurrent callers from
    each instantiating their own Lock for the same workflow_id (which would
    defeat the entire purpose).
    """
    async with _run_and_deploy_locks_guard:
        lock = _run_and_deploy_locks.get(workflow_id)
        if lock is None:
            lock = asyncio.Lock()
            _run_and_deploy_locks[workflow_id] = lock
        return lock


def _iso_utc(ts: float) -> str:
    """Convert a Unix timestamp to the project's tz-naive UTC ISO format.

    Matches the shape used elsewhere in the API (``datetime.utcnow().isoformat()``)
    so timestamps look consistent across endpoints, even though the value is
    semantically UTC. Centralizing here avoids the deprecated
    ``datetime.utcfromtimestamp`` call repeated at every callsite.
    """
    return datetime.fromtimestamp(ts, timezone.utc).replace(tzinfo=None).isoformat()


def _hash_api_key(api_key: str) -> str:
    """SHA-256 hex digest used to bind a deploy job to its trigger's API key.

    Cheap, constant-time-comparable, and one-way: we can store the digest in
    Redis (and serialize it via ``asdict(job)``) without exposing the key,
    while still verifying that polling /deploy-status came from the same
    caller that triggered the run.
    """
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


# ============================================================================
# /workflows/build — end-to-end workflow generation for external services
# ============================================================================


_BUILD_MAX_FILE_SIZE = 200 * 1024 * 1024  # 200 MB per file
_BUILD_MAX_TOTAL_BYTES = 1024 * 1024 * 1024  # 1 GB across the whole multipart body
_BUILD_MAX_RUNTIME_FILES = 20
_BUILD_MAX_OUTPUT_EXAMPLE_FILES = 5
_BUILD_CHUNK_SIZE = 1 << 16  # 64 KB per read — bounds peak RSS while draining


# Path-dangerous characters we replace with ``_``. Unicode-aware deny-list:
# keeps accented Latin (``Déclaration``), CJK, Cyrillic, etc. unchanged so
# the French/non-English filenames common in our user base survive, while
# neutralizing:
#   * path separators (``/`` ``\``) + fullwidth solidus (U+FF0F renders
#     as ``/`` and some downstream tooling normalizes it back)
#   * Windows-reserved chars (``:*?"<>|``)
#   * C0 control bytes (``\x00`` through ``\x1f``) + DEL (``\x7f``)
#   * Unicode formatting/bidi glyphs that re-order or hide adjacent text
#     without occupying visible space — RLM/LRM, the RLO/LRO override
#     pair (U+202E is the classic ``report.exe`` -> ``report.fdp.exe``
#     spoof), bidi isolates (U+2066-U+2069), zero-width joiners + word-
#     joiner, variation selectors (U+FE00-U+FE0F, used for homoglyph
#     rendering swaps), and the BOM (U+FEFF).
#   * Tag characters (U+E0000-U+E007F) — Plane-14 invisible ASCII
#     surrogates that LLMs read but humans cannot see. Currently the
#     dominant in-the-wild prompt-injection vector for "hidden text" in
#     filenames + UI labels.
#
# These render invisibly (or as path separators) yet feed straight into
# LLM prompt context, where they can flip display ordering, smuggle
# hidden instructions, or alter perceived file extensions.
#
# Python ``re`` operates on Unicode code points (not raw bytes), so a
# multi-byte UTF-8 character whose byte sequence happens to include 0x2F
# cannot smuggle a literal ``/`` through this regex — the character is a
# single code point that doesn't match ``[/]``. ``\U`` escapes resolve
# to astral-plane code points, which Python's re handles natively.
_FILENAME_BAD = re.compile(
    "["
    "\x00-\x1f\x7f"  # C0 controls + DEL
    "​-‏"  # ZWSP, ZWNJ, ZWJ, LRM, RLM
    "‪-‮"  # LRE, RLE, PDF, LRO, RLO (RTL-override spoof = U+202E)
    "⁠-⁤"  # WJ + invisible function-application/times/separator/plus
    "⁦-⁯"  # bidi isolates (LRI/RLI/FSI/PDI) + deprecated format
    "︀-️"  # variation selectors VS1-VS16 (homoglyph rendering)
    "﻿"  # BOM / zero-width no-break space
    "／"  # FULLWIDTH SOLIDUS (visually identical to /)
    "\U000e0000-\U000e007f"  # Plane-14 TAG characters — invisible LLM-readable text
    r'/\\:*?"<>|'  # path separators + Windows-reserved
    "]"
)
_BUILD_MAX_FILENAME = 200


def _sanitize_upload_filename(name: Optional[str]) -> str:
    """Strip path separators / control bytes / bidi spoofs from a multipart filename.

    C4 hardening: the bytes a multipart client puts in ``upload.filename``
    are untrusted. We forward them to Paradigm (which does not sanitize)
    and into LLM prompt context. The deny-list closes path-traversal +
    bidi/zero-width spoofs (U+202E etc.) while preserving Unicode letter
    scripts (``Déclaration.pdf``, ``報告書.pdf``) that legitimate
    non-English callers rely on.
    """
    if not name:
        return "unnamed"
    cleaned = _FILENAME_BAD.sub("_", name).strip(". ")
    cleaned = cleaned[:_BUILD_MAX_FILENAME]
    return cleaned or "unnamed"


@api_router.post(
    "/workflows/build",
    status_code=202,
    response_model=BuildAck,
    tags=["Cell-Based Workflows"],
)
async def build_workflow(
    raw_request: Request,
    description: str = Form(..., min_length=10, max_length=50_000),
    user_input: str = Form(default="", max_length=10_000),
    output_example_text: str = Form(default="", max_length=10_000),
    force: bool = Form(default=False),
    files: List[UploadFile] = File(default=[]),
    output_example_files: List[UploadFile] = File(default=[]),
) -> BuildAck:
    """Run the full pipeline (enhance -> plan -> upload -> execute -> deploy) end-to-end.

    Returns 202 immediately with a pre-allocated ``workflow_id`` and a
    ``status_url`` the caller polls via ``GET /api/workflows/{id}/deploy-status``.
    See ``docs/superpowers/specs/2026-05-15-workflow-build-endpoint-design.md``.
    """
    import uuid as _uuid
    from .workflow.build_pipeline import InMemoryFile, run_build_pipeline

    # C8: cheap caller-supplied checks first, so a request destined for
    # 400/413 doesn't masquerade as 503 / 401 when the server isn't fully
    # provisioned (e.g. missing ANTHROPIC_API_KEY).
    if len(files) > _BUILD_MAX_RUNTIME_FILES:
        raise HTTPException(
            status_code=400,
            detail="Too many runtime files (max {})".format(_BUILD_MAX_RUNTIME_FILES),
        )
    if len(output_example_files) > _BUILD_MAX_OUTPUT_EXAMPLE_FILES:
        raise HTTPException(
            status_code=400,
            detail="Too many output_example_files (max {})".format(
                _BUILD_MAX_OUTPUT_EXAMPLE_FILES
            ),
        )
    if not user_input.strip() and len(files) == 0:
        raise HTTPException(
            status_code=400,
            detail="Provide user_input, files, or both — workflow execution needs at least one input.",
        )

    # B5: explicit-only — no .env fallback. The route eventually exec()s
    # LLM-generated Python; the key authenticates the *caller*, so accepting
    # a server-stored key here would let any network caller drive the chain.
    api_key = get_paradigm_api_key_explicit(raw_request)
    validate_anthropic_api_key()
    autosave_disabled = _autosave_disabled(raw_request)

    # B4: rate-limit replays. Key is (api_key_hash, ip) so a leaked key is
    # bounded per source and a corporate NAT doesn't pool quota across
    # users. Limit is enforced *after* the explicit-key check so a 401
    # never burns quota.
    api_key_hash = _hash_api_key(api_key)
    try:
        _build_rate_limiter.check("{}:{}".format(api_key_hash, _client_ip(raw_request)))
    except RateLimited as rl:
        raise HTTPException(
            status_code=429,
            detail="Rate limit hit; retry in {}s".format(rl.retry_after_seconds),
            headers={"Retry-After": str(rl.retry_after_seconds)},
        )

    # Drain each UploadFile in chunks so the per-file and cumulative caps
    # abort before the full bytes hit RAM. With the old read-then-check
    # pattern, a single 5 GB upload would buffer fully before the 413 fired;
    # at N concurrent callers the peak RSS multiplied. The chunked path
    # caps peak RSS to ~_BUILD_CHUNK_SIZE per in-flight file.
    runtime_buffered: List[InMemoryFile] = []
    output_example_buffered: List[InMemoryFile] = []
    total_bytes = 0

    async def _buffer(upload: UploadFile, bucket: List[InMemoryFile]) -> None:
        nonlocal total_bytes
        read = 0
        buf = io.BytesIO()
        while True:
            chunk = await upload.read(_BUILD_CHUNK_SIZE)
            if not chunk:
                break
            read += len(chunk)
            total_bytes += len(chunk)
            if read > _BUILD_MAX_FILE_SIZE:
                raise HTTPException(
                    status_code=413,
                    detail="File {} exceeds the 200MB per-file limit".format(
                        _sanitize_upload_filename(upload.filename)
                    ),
                )
            if total_bytes > _BUILD_MAX_TOTAL_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail="Multipart body exceeds the 1GB total cap",
                )
            buf.write(chunk)
        bucket.append(
            InMemoryFile(
                filename=_sanitize_upload_filename(upload.filename),
                content=buf.getvalue(),
            )
        )

    for f in files:
        await _buffer(f, runtime_buffered)
    for f in output_example_files:
        await _buffer(f, output_example_buffered)

    workflow_id = str(_uuid.uuid4())
    agent_id_raw = raw_request.query_params.get("agent_id") or raw_request.headers.get(
        "X-Paradigm-Agent-Id"
    )
    try:
        agent_id = int(agent_id_raw) if agent_id_raw else None
    except ValueError:
        raise HTTPException(status_code=400, detail="agent_id must be an integer")
    cached_tools = get_cached_discovery(api_key)
    paradigm_tools_hash = compute_paradigm_tools_hash(cached_tools)
    public_base = _public_base_url(raw_request)
    public_origin = _public_origin(raw_request)
    # api_key_hash was computed up at the rate-limit check (B4) — reuse it.

    job = DeployJob(
        workflow_id=workflow_id,
        status="running",
        phase="enhancing",
        started_at=time.time(),
        user_input=user_input,
        attached_file_ids=[],
        api_key_hash=api_key_hash,
        total_cells=0,
        files_total=len(runtime_buffered),
    )
    deploy_job_store.save(job)

    task = asyncio.create_task(
        run_build_pipeline(
            workflow_id=workflow_id,
            description=description,
            user_input=user_input,
            runtime_files=runtime_buffered,
            output_example_text=output_example_text,
            output_example_files=output_example_buffered,
            force=force,
            api_key=api_key,
            agent_id=agent_id,
            cached_tools=cached_tools,
            paradigm_tools_hash=paradigm_tools_hash,
            autosave_disabled=autosave_disabled,
            public_base=public_base,
            public_origin=public_origin,
        )
    )
    # Same crash-safety callback as /run-and-deploy — an unhandled escape
    # from the background task lands the job in failed instead of leaving
    # the caller polling "running" forever. ``api_key`` is closed over so
    # the callback can redact it from a bare-key leak in str(exc) (the
    # api_key_hash on the job is one-way, so the key isn't reconstructible
    # from job state alone).
    task.add_done_callback(
        functools.partial(_finalize_bg_task_on_crash, workflow_id, api_key)
    )

    return BuildAck(
        workflow_id=workflow_id,
        status="running",
        phase="enhancing",
        started_at=_iso_utc(job.started_at),
        status_url="/api/workflows/{}/deploy-status".format(workflow_id),
    )


@api_router.post(
    "/workflows/{workflow_id}/run-and-deploy",
    status_code=202,
    response_model=RunAndDeployAck,
    tags=["Cell-Based Workflows"],
)
async def run_and_deploy_workflow(
    workflow_id: str,
    request: RunAndDeployRequest,
    raw_request: Request,
):
    """Run a workflow to completion and auto-deploy as both Web App and MCP.

    Fire-and-forget trigger for external apps (e.g. synthetic-workflow.lighton.ai):
    returns 202 immediately so the caller can drop the connection. The Workflow
    Builder owns the full execute + register lifecycle from this point on.

    Authentication is **explicit-only**: requires ``X-Paradigm-Api-Key``; the
    server's stored ``LIGHTON_API_KEY`` is never used here (same RCE-via-exec
    rationale as ``/workflows/build`` — the endpoint drives
    ``execute_and_register`` which exec()s LLM-generated cell code, so it must
    be gated on a credential the caller actually possesses). ``?api_key=…`` is
    not accepted (URLs leak to logs/history/referer).

    Idempotent within a single in-flight job: a second call against a workflow
    whose deploy is still ``running`` returns the same status URL instead of
    starting a duplicate execution.
    """
    validate_anthropic_api_key()
    # Explicit-only: this endpoint drives execute_and_register, which exec()s
    # LLM-generated cell code. Accepting the server .env fallback would let
    # any network caller hit the LLM-codegen-and-exec chain backed by the
    # server's stored key (same rationale as /workflows/build B5).
    api_key = get_paradigm_api_key_explicit(raw_request)
    autosave_disabled = _autosave_disabled(raw_request)

    workflow = workflow_executor.get_workflow(workflow_id)
    if not workflow:
        raise HTTPException(status_code=404, detail="Workflow not found")
    plan = workflow_executor.get_workflow_plan(workflow_id)
    if not plan:
        raise HTTPException(
            status_code=404,
            detail="Workflow plan not found (was the workflow created via /workflows-cell-based?)",
        )

    agent_id_raw = raw_request.query_params.get("agent_id") or raw_request.headers.get(
        "X-Paradigm-Agent-Id"
    )
    agent_id = int(agent_id_raw) if agent_id_raw else None
    cached_tools = get_cached_discovery(api_key)
    paradigm_tools_hash = compute_paradigm_tools_hash(cached_tools)
    public_base = _public_base_url(raw_request)
    public_origin = _public_origin(raw_request)
    api_key_hash = _hash_api_key(api_key)

    lock = await _get_run_and_deploy_lock(workflow_id)
    async with lock:
        existing = deploy_job_store.get(workflow_id)
        if existing and existing.status == "running":
            # Existing-job branch must also enforce the API-key gate: otherwise
            # polling /deploy-status would still leak the prior caller's tokens
            # to whoever can guess the workflow_id (the C1 bypass).
            if existing.api_key_hash and not secrets.compare_digest(
                existing.api_key_hash, api_key_hash
            ):
                raise HTTPException(
                    status_code=403,
                    detail="A deploy is already in progress under a different API key",
                )
            return RunAndDeployAck(
                workflow_id=workflow_id,
                status=existing.status,
                started_at=_iso_utc(existing.started_at),
                status_url="/api/workflows/{}/deploy-status".format(workflow_id),
                message="Deploy already in progress; returning existing job",
            )

        job = DeployJob(
            workflow_id=workflow_id,
            status="running",
            started_at=time.time(),
            user_input=request.user_input,
            attached_file_ids=list(request.attached_file_ids or []),
            api_key_hash=api_key_hash,
            total_cells=len(plan.cells),
        )
        deploy_job_store.save(job)

    task = asyncio.create_task(
        _run_and_deploy_background(
            workflow_id=workflow_id,
            user_input=request.user_input,
            attached_file_ids=list(request.attached_file_ids or []),
            api_key=api_key,
            agent_id=agent_id,
            cached_tools=cached_tools,
            paradigm_tools_hash=paradigm_tools_hash,
            attached_files=request.attached_files,
            loaded_saved_workflow_id=request.loaded_saved_workflow_id,
            autosave_disabled=autosave_disabled,
            public_base=public_base,
            public_origin=public_origin,
        )
    )
    # Surface uncaught exceptions in the detached task as a failed terminal
    # state — otherwise the job sits in "running" forever and the poller
    # can't tell a hang apart from a crash. Catches BaseException so an
    # asyncio.CancelledError during shutdown also lands in storage.
    # ``api_key`` is closed over so the callback can redact it from a
    # bare-key leak in str(exc).
    task.add_done_callback(
        functools.partial(_finalize_bg_task_on_crash, workflow_id, api_key)
    )

    return RunAndDeployAck(
        workflow_id=workflow_id,
        status="running",
        started_at=_iso_utc(job.started_at),
        status_url="/api/workflows/{}/deploy-status".format(workflow_id),
    )


def _finalize_bg_task_on_crash(
    workflow_id: str, api_key: str, task: asyncio.Task
) -> None:
    """If the bg task ended with an exception, force the job into ``failed``.

    Normal completion already writes ``status=completed`` from inside the
    task body. This callback only kicks in when an exception escaped the
    try/except in ``_run_and_deploy_background`` (e.g. it raised before
    entering the try, or asyncio cancelled it), in which case the job
    would otherwise be stuck on ``running`` until its Redis TTL.

    ``api_key`` is the caller-supplied Paradigm key for the triggering
    request — passed in so it can be redacted from the stringified
    exception even on the crash-outside-try/except path. Without it, a
    bare-key leak (e.g. ``RuntimeError("auth failed for key <paradigm-key>")``)
    would land verbatim in ``job.error`` and be returned by /deploy-status
    to any holder of the matching ``api_key_hash``.
    """
    try:
        task.result()
        return  # clean exit, nothing to do
    except asyncio.CancelledError as e:
        reason = "Background task cancelled: {}".format(e)
    except BaseException as e:  # noqa: BLE001 — any escape is a crash
        logger.exception(
            "[run-and-deploy] %s: background task crashed outside try/except",
            workflow_id,
        )
        reason = "Background task crashed: {}".format(e)
    job = deploy_job_store.get(workflow_id)
    if job and job.status == "running":
        job.status = "failed"
        # The bg task escaped *outside* its own try/except, so job.phase
        # was never advanced to the failing sub-phase. Mark phase=failed
        # so /deploy-status doesn't show e.g. phase=enhancing alongside
        # status=failed, which the spec table reserves for an enhancer
        # raise.
        job.phase = "failed"
        extra_secrets = [
            api_key,
            settings.anthropic_api_key,
            settings.lighton_api_key,
        ]
        job.error = redact_and_cap(reason, extra_secrets, 500)
        job.completed_at = time.time()
        deploy_job_store.save(job)


async def _run_and_deploy_background(
    *,
    workflow_id: str,
    user_input: str,
    attached_file_ids: List[int],
    api_key: str,
    agent_id: Optional[int],
    cached_tools: Optional[AgentDiscoveryResponse],
    paradigm_tools_hash: Optional[str],
    attached_files: Optional[List[AttachedFileRef]],
    loaded_saved_workflow_id: Optional[str],
    autosave_disabled: bool,
    public_base: str,
    public_origin: str,
) -> None:
    """Drive the workflow stepwise/parallel to completion, then register both gateways.

    Runs detached from the request that triggered it so the caller can drop the
    HTTP connection. Every state transition is persisted via ``deploy_job_store``
    so the poller sees forward progress.
    """
    job = deploy_job_store.get(workflow_id)
    if not job:
        # Should be unreachable — the endpoint just saved the job inside the
        # lock — but if Redis evicted the row or some other process cleared
        # the in-memory cache, persisting a failed marker is better than
        # leaving the poller hanging on "running" forever.
        logger.error(
            "run-and-deploy background: no job state for %s — writing failed marker",
            workflow_id,
        )
        deploy_job_store.save(
            DeployJob(
                workflow_id=workflow_id,
                status="failed",
                phase="failed",
                started_at=time.time(),
                user_input=user_input,
                attached_file_ids=list(attached_file_ids),
                api_key_hash=_hash_api_key(api_key),
                completed_at=time.time(),
                error="Job state lost between trigger and background-task start",
            )
        )
        return
    from .workflow.build_pipeline import execute_and_register

    try:
        await execute_and_register(
            job=job,
            workflow_id=workflow_id,
            user_input=user_input,
            attached_file_ids=list(attached_file_ids),
            api_key=api_key,
            agent_id=agent_id,
            cached_tools=cached_tools,
            paradigm_tools_hash=paradigm_tools_hash,
            attached_files=attached_files,
            loaded_saved_workflow_id=loaded_saved_workflow_id,
            autosave_disabled=autosave_disabled,
            public_base=public_base,
            public_origin=public_origin,
        )
    except Exception as e:
        logger.exception("[run-and-deploy] %s: failed", workflow_id)
        job.status = "failed"
        # Preserve job.phase — execute_and_register sets it to the phase
        # it's working in (executing / deploying), and that value localizes
        # the failure for /deploy-status pollers. Overwriting to "failed"
        # here would collapse the two distinct failure modes into one.
        # Redact before truncating: a wrapped request URL with ``?api_key=…``
        # or a Bearer token in a provider exception body would otherwise be
        # persisted into the DeployJob store and returned by /deploy-status
        # to anyone holding the matching api_key_hash.
        extra_secrets = [api_key, settings.anthropic_api_key, settings.lighton_api_key]
        job.error = redact_and_cap(
            "phase={}: {}".format(job.phase, str(e)), extra_secrets, 500
        )
        job.completed_at = time.time()
        deploy_job_store.save(job)


@api_router.get(
    "/workflows/{workflow_id}/deploy-status",
    response_model=DeployJobStatusResponse,
    tags=["Cell-Based Workflows"],
)
async def get_deploy_status(workflow_id: str, raw_request: Request):
    """Return the current state of a run-and-deploy job.

    Gated on the Paradigm API key: a job is bound to the SHA-256 hash of the
    key that triggered it, and /deploy-status verifies the caller's key hashes
    to the same value. This prevents anyone who guesses or scrapes a
    workflow_id from harvesting the ``web_access_token`` / ``mcp_bearer_token``
    that get embedded in the response on completion.

    404s if the caller never triggered ``/run-and-deploy`` for this workflow —
    we never auto-create a job here, so absence really does mean "no deploy".
    403 on a successful API-key check against the wrong job.
    """
    api_key = get_paradigm_api_key(raw_request)
    job = deploy_job_store.get(workflow_id)
    if not job:
        raise HTTPException(
            status_code=404,
            detail="No deploy job found for workflow {}".format(workflow_id),
        )
    # C7: refuse to serve any job without an api_key_hash — a missing hash
    # means the gate would silently degrade to world-readable, which is
    # exactly the bypass we're defending against. Both /workflows/build
    # and /run-and-deploy always set the hash today, so an absent value
    # is either a corrupted record or a future code path that forgot to
    # set it. 403 in either case.
    if not job.api_key_hash or not secrets.compare_digest(
        job.api_key_hash, _hash_api_key(api_key)
    ):
        raise HTTPException(
            status_code=403,
            detail="API key does not match the one that triggered this deploy",
        )
    return DeployJobStatusResponse(
        workflow_id=job.workflow_id,
        status=job.status,
        started_at=_iso_utc(job.started_at),
        completed_at=_iso_utc(job.completed_at) if job.completed_at else None,
        cells_completed=job.cells_completed,
        total_cells=job.total_cells,
        last_event_type=job.last_event_type,
        error=job.error,
        web_url=job.web_url,
        web_url_no_token=job.web_url_no_token,
        web_access_token=job.web_access_token,
        web_workflow_name=job.web_workflow_name,
        web_workflow_description=job.web_workflow_description,
        mcp_url=job.mcp_url,
        mcp_bearer_token=job.mcp_bearer_token,
        mcp_tool_name=job.mcp_tool_name,
        # /workflows/build fields (default to safe values for legacy
        # /run-and-deploy jobs that predate them).
        phase=getattr(job, "phase", "running"),
        enhancement_questions=list(getattr(job, "enhancement_questions", []) or []),
        enhancement_warnings=list(getattr(job, "enhancement_warnings", []) or []),
        files_uploaded=getattr(job, "files_uploaded", 0) or 0,
        files_total=getattr(job, "files_total", 0) or 0,
        plan_total_cells=getattr(job, "plan_total_cells", 0) or 0,
    )


@api_router.get(
    "/workflows/{workflow_id}/execution-status", tags=["Cell-Based Workflows"]
)
async def get_workflow_execution_status(workflow_id: str):
    """Get the current execution status of a workflow."""
    execution_state = get_execution_status(workflow_id)

    if not execution_state:
        return {"workflow_id": workflow_id, "is_executing": False, "status": "idle"}

    return {
        "workflow_id": workflow_id,
        "is_executing": execution_state.get("status") == "running",
        "status": execution_state.get("status"),
        "started_at": execution_state.get("started_at").isoformat()
        if execution_state.get("started_at")
        else None,
        "cancelled": execution_state.get("cancelled", False),
    }


@api_router.get(
    "/workflows/{workflow_id}/plan",
    response_model=WorkflowPlanResponse,
    tags=["Cell-Based Workflows"],
)
async def get_workflow_plan(workflow_id: str):
    """Retrieve the execution plan for a cell-based workflow."""
    try:
        workflow = workflow_executor.get_workflow(workflow_id)
        if not workflow:
            raise HTTPException(
                status_code=404, detail="Workflow not found: {}".format(workflow_id)
            )

        plan = workflow_executor.get_workflow_plan(workflow_id)
        if not plan:
            raise HTTPException(
                status_code=404,
                detail="Plan not found for workflow: {}".format(workflow_id),
            )

        cells_response = [
            CellResponse(
                id=cell.id,
                step_number=cell.step_number,
                name=cell.name,
                description=cell.description,
                layer=cell.layer,
                sublayer_index=cell.sublayer_index,
                display_step=cell.get_display_step(),
                depends_on=cell.depends_on,
                status=CellStatusEnum(cell.status.value),
                inputs_required=cell.inputs_required,
                outputs_produced=cell.outputs_produced,
                paradigm_tools_used=cell.paradigm_tools_used,
                generated_code=cell.generated_code,
                code_description=cell.code_description,
                success_criteria=cell.success_criteria,
                output=cell.output,
                output_variables=cell.output_variables,
                execution_time=cell.execution_time,
                executed_at=cell.executed_at,
                error=cell.error,
                evaluation_score=cell.evaluation_score,
                evaluation_attempts=cell.evaluation_attempts,
            )
            for cell in plan.cells
        ]

        return WorkflowPlanResponse(
            id=plan.id,
            total_cells=len(plan.cells),
            total_layers=plan.get_max_layer(),
            is_parallel=plan.is_parallel_workflow(),
            cells=cells_response,
            shared_context_schema=plan.shared_context_schema,
            status=plan.status,
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to get workflow plan: {}".format(str(e)))
        raise HTTPException(
            status_code=500, detail="Failed to get workflow plan: {}".format(str(e))
        )


@api_router.post(
    "/workflows/{workflow_id}/cells/{cell_id}/approve", tags=["Cell-Based Workflows"]
)
async def approve_cell(workflow_id: str, cell_id: str):
    """Acknowledge approval of a cell's output."""
    try:
        logger.info(
            "Cell approved by user: {} in workflow {}".format(cell_id, workflow_id)
        )

        workflow = workflow_executor.get_workflow(workflow_id)
        if not workflow:
            raise HTTPException(
                status_code=404, detail="Workflow not found: {}".format(workflow_id)
            )

        return {
            "success": True,
            "message": "Cell {} approved successfully".format(cell_id),
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to approve cell: {}".format(str(e)))
        raise HTTPException(
            status_code=500, detail="Failed to approve cell: {}".format(str(e))
        )


@api_router.post(
    "/workflows/{workflow_id}/cells/{cell_id}/rerun", tags=["Cell-Based Workflows"]
)
async def rerun_cell(workflow_id: str, cell_id: str, raw_request: Request):
    """Rerun a specific cell with its current code and the latest execution context."""
    api_key = get_paradigm_api_key(raw_request)

    try:
        logger.info("Rerunning cell {} in workflow {}".format(cell_id, workflow_id))

        workflow = workflow_executor.get_workflow(workflow_id)
        if not workflow:
            raise HTTPException(
                status_code=404, detail="Workflow not found: {}".format(workflow_id)
            )

        plan = workflow_executor.get_workflow_plan(workflow_id)
        if not plan:
            raise HTTPException(
                status_code=404,
                detail="Plan not found for workflow: {}".format(workflow_id),
            )

        cell = None
        for c in plan.cells:
            if c.id == cell_id:
                cell = c
                break

        if not cell:
            raise HTTPException(
                status_code=404, detail="Cell not found: {}".format(cell_id)
            )

        execution_context = workflow_executor.get_execution_context(workflow_id)

        if not execution_context:
            execution_context = {"user_input": "", "attached_file_ids": []}
            logger.warning("No execution context found, using empty context")

        agent_id = raw_request.query_params.get("agent_id") or raw_request.headers.get(
            "X-Paradigm-Agent-Id"
        )
        cached_tools = get_cached_discovery(api_key)
        executor = CellExecutor(
            paradigm_api_key=api_key,
            agent_id=int(agent_id) if agent_id else None,
            available_tools=cached_tools,
        )

        try:
            import asyncio

            cell_result = await asyncio.wait_for(
                executor._execute_cell_code(
                    cell.generated_code, execution_context, cell.id
                ),
                timeout=executor.max_cell_execution_time,
            )

            output_variables = cell_result.get("variables", {})
            output_text = cell_result.get("output", "")

            execution_context.update(output_variables)
            workflow_executor.store_execution_context(workflow_id, execution_context)

            formatted_outputs = executor._format_output_variables(output_variables)

            cell.mark_completed(
                output=output_text, variables=output_variables, execution_time=0
            )
            workflow_executor.store_workflow_plan(workflow_id, plan)

            logger.info(
                "Successfully reran cell {} with {} outputs".format(
                    cell_id, len(output_variables)
                )
            )

            return {
                "success": True,
                "output": output_text,
                "variables": list(output_variables.keys()),
                "variable_values": formatted_outputs,
                "code": cell.generated_code,
            }

        except asyncio.TimeoutError:
            error_msg = "Cell execution timed out after {}s".format(
                executor.max_cell_execution_time
            )
            logger.error(error_msg)
            raise HTTPException(status_code=500, detail=error_msg)

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to rerun cell: {}".format(str(e)))
        raise HTTPException(
            status_code=500, detail="Failed to rerun cell: {}".format(str(e))
        )


@api_router.post(
    "/workflows/{workflow_id}/cells/{cell_id}/execute-single",
    tags=["Cell-Based Workflows"],
)
async def execute_single_cell(
    workflow_id: str,
    cell_id: str,
    request: CellExecuteSingleRequest,
    raw_request: Request,
):
    """Execute a single cell with provided input and context."""
    validate_anthropic_api_key()
    api_key = get_paradigm_api_key(raw_request)

    try:
        logger.info(
            "Executing single cell {} in workflow {} with input: {}".format(
                cell_id,
                workflow_id,
                request.user_input[:50] if request.user_input else "(empty)",
            )
        )

        workflow = workflow_executor.get_workflow(workflow_id)
        if not workflow:
            raise HTTPException(
                status_code=404, detail="Workflow not found: {}".format(workflow_id)
            )

        plan = workflow_executor.get_workflow_plan(workflow_id)
        if not plan:
            raise HTTPException(
                status_code=404,
                detail="Plan not found for workflow: {}".format(workflow_id),
            )

        cell = None
        for c in plan.cells:
            if c.id == cell_id:
                cell = c
                break

        if not cell:
            raise HTTPException(
                status_code=404, detail="Cell not found: {}".format(cell_id)
            )

        context = {
            "user_input": request.user_input,
            "attached_file_ids": request.attached_file_ids or [],
        }

        if request.execution_context:
            context.update(request.execution_context)

        agent_id = raw_request.query_params.get("agent_id") or raw_request.headers.get(
            "X-Paradigm-Agent-Id"
        )
        cached_tools = get_cached_discovery(api_key)
        executor = CellExecutor(
            paradigm_api_key=api_key,
            agent_id=int(agent_id) if agent_id else None,
            available_tools=cached_tools,
        )

        if not cell.generated_code:
            logger.info(
                "Cell {} has no generated code, generating now...".format(cell_id)
            )
            try:
                code = await executor.cell_generator.generate_cell_code(
                    cell=cell,
                    available_context=plan.shared_context_schema or {},
                    workflow_description=workflow.description,
                )
                cell.mark_ready(code, cell.description)
                workflow_executor.store_workflow_plan(workflow_id, plan)
                logger.info(
                    "Generated code for cell {} ({} chars)".format(cell_id, len(code))
                )
            except Exception as gen_error:
                logger.error(
                    "Failed to generate code for cell {}: {}".format(
                        cell_id, str(gen_error)
                    )
                )
                raise HTTPException(
                    status_code=500,
                    detail="Failed to generate code for cell: {}".format(
                        str(gen_error)
                    ),
                )

        try:
            import asyncio

            cell_result = await asyncio.wait_for(
                executor._execute_cell_code(cell.generated_code, context, cell.id),
                timeout=executor.max_cell_execution_time,
            )

            output_variables = cell_result.get("variables", {})
            output_text = cell_result.get("output", "")

            formatted_outputs = executor._format_output_variables(output_variables)

            logger.info(
                "Successfully executed cell {} with {} outputs".format(
                    cell_id, len(output_variables)
                )
            )

            return {
                "success": True,
                "output": output_text,
                "variables": list(output_variables.keys()),
                "variable_values": formatted_outputs,
                "output_variables": output_variables,  # Raw variables for next cell's context
                "code": cell.generated_code,
            }

        except asyncio.TimeoutError:
            error_msg = "Cell execution timed out after {}s".format(
                executor.max_cell_execution_time
            )
            logger.error(error_msg)
            raise HTTPException(status_code=500, detail=error_msg)

        except Exception as e:
            logger.error("Cell execution failed: {}".format(str(e)))
            raise HTTPException(
                status_code=500, detail="Cell execution failed: {}".format(str(e))
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to execute single cell: {}".format(str(e)))
        raise HTTPException(
            status_code=500, detail="Failed to execute single cell: {}".format(str(e))
        )


@api_router.post(
    "/workflows/{workflow_id}/cells/{cell_id}/feedback", tags=["Cell-Based Workflows"]
)
async def submit_cell_feedback(
    workflow_id: str, cell_id: str, request: CellFeedbackRequest, raw_request: Request
):
    """Regenerate a cell's code incorporating user feedback."""
    try:
        feedback = request.feedback.strip()

        logger.info(
            "Received feedback for cell {} in workflow {}: {}".format(
                cell_id, workflow_id, feedback[:100]
            )
        )

        workflow = workflow_executor.get_workflow(workflow_id)
        if not workflow:
            raise HTTPException(
                status_code=404, detail="Workflow not found: {}".format(workflow_id)
            )

        plan = workflow_executor.get_workflow_plan(workflow_id)
        if not plan:
            raise HTTPException(
                status_code=404,
                detail="Plan not found for workflow: {}".format(workflow_id),
            )

        cell = None
        for c in plan.cells:
            if c.id == cell_id:
                cell = c
                break

        if not cell:
            raise HTTPException(
                status_code=404, detail="Cell not found: {}".format(cell_id)
            )

        api_key = get_paradigm_api_key(raw_request)
        agent_id = raw_request.query_params.get("agent_id") or raw_request.headers.get(
            "X-Paradigm-Agent-Id"
        )
        cached_tools = get_cached_discovery(api_key)
        executor = CellExecutor(
            paradigm_api_key=api_key,
            agent_id=int(agent_id) if agent_id else None,
            available_tools=cached_tools,
        )

        feedback_context = """CELL DESCRIPTION:
{cell_description}

USER FEEDBACK ON CODE:
{feedback}

INSTRUCTIONS:
Please regenerate the complete cell code incorporating the user's feedback above.
- Address all points in the user's feedback
- Maintain the same inputs and outputs as specified in the cell plan
- Follow all coding guidelines and best practices from the cell generation prompt
- Keep the code standalone with full API documentation""".format(
            cell_description=cell.description or "No description available",
            feedback=feedback,
        )

        new_code = await executor.fix_cell_code(
            cell=cell,
            failed_code=cell.generated_code or "",
            error_message=feedback_context,
            execution_context=plan.shared_context_schema or {},
            workflow_description=workflow.description,
            attempt_number=1,
        )

        if not new_code:
            raise Exception("Failed to regenerate code with feedback")

        cell.generated_code = new_code
        cell.status = CellStatus.READY
        cell.use_saved_code = False
        workflow_executor.store_workflow_plan(workflow_id, plan)

        logger.info(
            "Successfully regenerated code for cell {} with user feedback".format(
                cell_id
            )
        )

        return {
            "success": True,
            "message": "Cell code regenerated successfully",
            "new_code": new_code,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to process cell feedback: {}".format(str(e)))
        raise HTTPException(
            status_code=500, detail="Failed to process cell feedback: {}".format(str(e))
        )


@api_router.post(
    "/workflows/{workflow_id}/cells/{cell_id}/success-criteria",
    tags=["Cell-Based Workflows"],
)
async def update_cell_success_criteria(
    workflow_id: str, cell_id: str, request: SuccessCriteriaRequest
):
    """Update a cell's success criteria and reset it and dependents for re-execution."""
    try:
        logger.info(
            "Updating success criteria for cell {} in workflow {}".format(
                cell_id, workflow_id
            )
        )

        workflow = workflow_executor.get_workflow(workflow_id)
        if not workflow:
            raise HTTPException(
                status_code=404, detail="Workflow not found: {}".format(workflow_id)
            )

        plan = workflow_executor.get_workflow_plan(workflow_id)
        if not plan:
            raise HTTPException(
                status_code=404,
                detail="Plan not found for workflow: {}".format(workflow_id),
            )

        cell = None
        for c in plan.cells:
            if c.id == cell_id:
                cell = c
                break

        if not cell:
            raise HTTPException(
                status_code=404, detail="Cell not found: {}".format(cell_id)
            )

        cell.success_criteria = request.success_criteria

        # Reset cell and dependents: keep code, clear execution results
        cell.status = CellStatus.READY
        cell.output = None
        cell.output_variables = None
        cell.error = None

        for dep_cell in plan.cells:
            if cell_id in dep_cell.depends_on or dep_cell.layer > cell.layer:
                dep_cell.status = CellStatus.READY
                dep_cell.output = None
                dep_cell.output_variables = None
                dep_cell.error = None

        workflow_executor.store_workflow_plan(workflow_id, plan)

        logger.info("Successfully updated success criteria for cell {}".format(cell_id))

        return {
            "success": True,
            "cell_id": cell_id,
            "message": "Success criteria updated. Cell and dependent cells reset for re-execution.",
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to update success criteria: {}".format(str(e)))
        raise HTTPException(
            status_code=500,
            detail="Failed to update success criteria: {}".format(str(e)),
        )


@api_router.post("/files/upload", response_model=FileUploadResponse, tags=["Files"])
async def upload_file(raw_request: Request, file: UploadFile = File(...)):
    """Upload a file to Paradigm and wait for embedding to complete."""
    api_key = get_paradigm_api_key(raw_request)

    logger.info(f"Uploading file: {file.filename}")

    # Read file and enforce size limit (200MB) to prevent OOM
    file_content = await file.read()
    if not file_content:
        # Reject empty uploads up front with a clear 400 — Paradigm would
        # otherwise fail mid-embedding and surface as an opaque 500.
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    MAX_FILE_SIZE = 200 * 1024 * 1024  # 200MB
    if len(file_content) > MAX_FILE_SIZE:
        raise HTTPException(
            status_code=413, detail="File too large. Maximum size is 200MB."
        )

    # Created outside the try so the finally clause can always close it.
    # Issue #28B: leaving the client unclosed leaks an aiohttp ClientSession
    # per request, which exhausts file descriptors over a long-lived backend.
    client = ParadigmClient(api_key=api_key)
    try:
        result = await client.upload_file(
            file_content=file_content, filename=file.filename, wait_for_embedding=True
        )

        logger.info(f"File uploaded successfully: {result.get('id')}")

        # Tee the bytes to local fixture storage so the workflow package can
        # later embed the user's original input examples in the downloaded ZIP.
        # Skipped on Vercel — its FS is effectively read-only — and on errors.
        if not settings.is_vercel:
            try:
                fid = result.get("id") or result.get("file_id")
                if fid is not None:
                    save_fixture(int(fid), file.filename or "fixture", file_content)
            except Exception as fixture_err:
                logger.warning(
                    "Fixture capture failed for %s: %s", file.filename, fixture_err
                )

        return FileUploadResponse(**result)

    except Exception as e:
        logger.error(f"Failed to upload file: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to upload file: {str(e)}")
    finally:
        await client.close()


@api_router.get("/files/{file_id}", response_model=FileInfoResponse, tags=["Files"])
async def get_file_info(
    file_id: int, raw_request: Request, include_content: bool = False
):
    """Retrieve metadata and optionally content of an uploaded file."""
    api_key = get_paradigm_api_key(raw_request)

    client = ParadigmClient(api_key=api_key)
    try:
        result = await client.get_file(file_id, include_content)
        return FileInfoResponse(**result)

    except Exception as e:
        # ParadigmClient.get_file raises with "not found" on a 404. Surface that
        # as a 404 rather than a blanket 500 so callers can tell a missing file
        # apart from a real backend fault.
        if "not found" in str(e).lower():
            raise HTTPException(status_code=404, detail=f"File {file_id} not found")
        logger.error(f"Failed to get file info for {file_id}: {str(e)}")
        raise HTTPException(
            status_code=500, detail=f"Failed to get file info: {str(e)}"
        )
    finally:
        await client.close()


@api_router.delete("/files/{file_id}", tags=["Files"])
async def delete_file(file_id: int, raw_request: Request):
    """Permanently delete an uploaded file from Paradigm."""
    api_key = get_paradigm_api_key(raw_request)

    client = ParadigmClient(api_key=api_key)
    try:
        success = await client.delete_file(file_id)
    except Exception as e:
        logger.error(f"Failed to delete file {file_id}: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to delete file: {str(e)}")
    finally:
        await client.close()

    # delete_file returns False when Paradigm reports the file doesn't exist.
    # Map that to 404 (checked outside the try so it isn't re-wrapped as 500).
    if not success:
        raise HTTPException(status_code=404, detail=f"File {file_id} not found")
    return {"success": True, "message": f"File {file_id} deleted successfully"}


@api_router.get("/files/{file_id}/chunks", tags=["Files"])
async def get_file_chunks(file_id: int, raw_request: Request):
    """Get parsed text chunks from an uploaded file."""
    api_key = get_paradigm_api_key(raw_request)

    client = ParadigmClient(api_key=api_key)
    try:
        result = await client.get_file_chunks(file_id)
        return result

    except Exception as e:
        logger.error(f"Failed to get file chunks for {file_id}: {str(e)}")
        raise HTTPException(
            status_code=500, detail=f"Failed to get file chunks: {str(e)}"
        )
    finally:
        await client.close()


# ---------------------------------------------------------------------------
# Report download endpoint
# ---------------------------------------------------------------------------
from pydantic import BaseModel, Field  # noqa: E402


class _ReportExampleRequest(BaseModel):
    example_id: str
    query: str = ""
    cells: list[dict] = Field(default_factory=list)
    final_output_variables: dict[str, str] = Field(default_factory=dict)


class _ReportRequest(BaseModel):
    format: Literal["pdf", "docx"]
    workflow_name: str = "Workflow"
    workflow_description: str = ""
    examples: list[_ReportExampleRequest] = Field(min_length=1)


_REPORT_MEDIA_TYPES = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


@api_router.post("/workflows/{workflow_id}/report", tags=["Workflow Runner"])
async def download_workflow_report(workflow_id: str, request: _ReportRequest):
    """Render the workflow's run as PDF or DOCX (zipped if N>1 examples)."""
    from .reporting import (
        CellReport,
        ReportPayload,
        bundle_reports,
    )

    payloads: list[ReportPayload] = []
    for ex in request.examples:
        cells = [CellReport.model_validate(c) for c in ex.cells]
        payloads.append(
            ReportPayload(
                workflow_name=request.workflow_name,
                workflow_description=request.workflow_description,
                workflow_id=workflow_id,
                run_id=ex.example_id,
                user_input=ex.query,
                status="completed",
                cells=cells,
                final_output_variables=ex.final_output_variables,
                generated_at=datetime.now(timezone.utc),
            )
        )

    filename, data = bundle_reports(payloads, request.format)
    if filename.endswith(".zip"):
        media_type = "application/zip"
    else:
        media_type = _REPORT_MEDIA_TYPES[request.format]
    return Response(
        content=data,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@api_router.post("/workflow/generate-package/{workflow_id}", tags=["Workflow Runner"])
async def generate_workflow_package(workflow_id: str):
    """Download a standalone runner package ZIP for a workflow.

    Snapshots the cached web-app registration, so the live ``/app/{id}/`` and
    the downloaded ZIP always carry the same workflow code + UI config. If the
    workflow hasn't been deployed yet, deploys it first (the heavy LLM-driven
    UI analysis only runs once per deploy).
    """
    if settings.is_vercel:
        raise HTTPException(
            status_code=503,
            detail="Package generation is only available in local development. Please run the Workflow Builder locally to generate packages.",
        )

    try:
        reg = web_gateway.get_registration(workflow_id)
        if not reg:
            logger.info(
                "No web registration for %s — auto-deploying before download",
                workflow_id,
            )
            try:
                reg = await web_gateway.register(workflow_id)
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e))

        zip_buffer = web_gateway.build_download_zip(reg)
        filename = "workflow-{slug}-{short}.zip".format(
            slug=reg.workflow_name_slug, short=workflow_id[:8]
        )
        logger.info("Package generated: %s", filename)

        return StreamingResponse(
            zip_buffer,
            media_type="application/zip",
            headers={"Content-Disposition": "attachment; filename={}".format(filename)},
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Failed to generate package")
        raise HTTPException(
            status_code=500,
            detail="Failed to generate package: {}".format(e),
        )


@api_router.post(
    "/workflow/generate-mcp-package/{workflow_id}", tags=["Workflow Runner"]
)
async def generate_mcp_package(workflow_id: str):
    """Generate an MCP server package as a ZIP file for Claude Desktop integration."""
    # Disabled on Vercel to stay within 12 Serverless Functions limit
    if settings.is_vercel:
        raise HTTPException(
            status_code=503,
            detail="MCP package generation is only available in local development. Please run the Workflow Builder locally to generate packages.",
        )

    try:
        from .workflow.generators.mcp_package import (
            MCPPackageGenerator,
            extract_workflow_parameters_simple,
        )
        from .workflow.core.analyzer import generate_simple_description

        logger.info("Generating MCP package for workflow: {}".format(workflow_id))

        workflow = workflow_executor.get_workflow(workflow_id)
        if not workflow:
            raise HTTPException(
                status_code=404, detail="Workflow not found: {}".format(workflow_id)
            )

        workflow_code = workflow.generated_code

        # For cell-based workflows, combine cell code into a single module
        if not workflow_code:
            plan = workflow_executor.get_workflow_plan(workflow_id)
            if plan and plan.cells:
                has_code = any(cell.generated_code for cell in plan.cells)
                if has_code:
                    from .workflow.cell.combiner import combine_workflow_cells

                    workflow_code = combine_workflow_cells(
                        plan=plan, workflow_description=workflow.description or ""
                    )
                    logger.info(
                        "Combined {} cells into clean workflow code for MCP package".format(
                            len(plan.cells)
                        )
                    )

        if not workflow_code:
            raise HTTPException(
                status_code=400,
                detail="Workflow has no generated code. Please ensure the workflow has been executed at least once.",
            )

        logger.info("Generating simple description...")
        try:
            simple_description = await generate_simple_description(
                workflow_description=workflow.description or "",
                workflow_name=workflow.name or "Unnamed Workflow",
            )
            logger.info("Simple description generated: {}".format(simple_description))
        except Exception as e:
            logger.warning(
                "Failed to generate simple description: {}. Using original.".format(e)
            )
            simple_description = workflow.description or "Generated workflow"

        workflow_parameters = extract_workflow_parameters_simple(
            workflow.name or "Unnamed Workflow"
        )
        workflow_output_format = "JSON object containing the workflow results, including any analysis, extracted data, or generated content."

        mcp_generator = MCPPackageGenerator(
            workflow_name=workflow.name or "Unnamed Workflow",
            workflow_description=simple_description,
            workflow_code=workflow_code,
            workflow_parameters=workflow_parameters,
            workflow_output_format=workflow_output_format,
        )

        zip_buffer = mcp_generator.generate_zip()

        raw_name = workflow.name or "workflow"
        workflow_name_slug = re.sub(r"[^a-z0-9]+", "-", raw_name.lower()).strip("-")[
            :50
        ]
        filename = "mcp-{}-{}.zip".format(workflow_name_slug, workflow_id[:8])

        logger.info("MCP package generated successfully: {}".format(filename))

        return StreamingResponse(
            zip_buffer,
            media_type="application/zip",
            headers={"Content-Disposition": "attachment; filename={}".format(filename)},
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to generate MCP package: {}".format(str(e)))
        raise HTTPException(
            status_code=500, detail="Failed to generate MCP package: {}".format(str(e))
        )


# ============================================================================
# MCP Gateway
# ============================================================================
#
# These routes turn the running backend into a multi-tenant MCP-over-HTTP
# server. Clicking "Deploy as MCP Server" in the UI hits the deploy-mcp
# endpoint below; that registers the workflow with mcp_gateway and returns a
# URL + bearer token. Paradigm (or any HTTP MCP client) then talks to the
# routes mounted under /mcp/{workflow_id}/...

from fastapi import Header
from pydantic import BaseModel

mcp_router = APIRouter()


class MCPToolCallRequest(BaseModel):
    """Body of POST /mcp/{workflow_id}/tools/call — matches the http_server.py template."""

    name: str
    arguments: Dict[str, Any] = {}


def _public_base_url(request: Request) -> str:
    """Return the externally reachable base URL of this server.

    Prefers PUBLIC_BASE_URL env var (recommended for Render / Cloud Run);
    otherwise reconstructs from the inbound request, which works behind a
    single trusted proxy.
    """
    if settings.public_base_url:
        return settings.public_base_url
    return str(request.base_url).rstrip("/")


@api_router.post("/workflow/deploy-mcp/{workflow_id}", tags=["MCP"])
async def deploy_workflow_as_mcp(workflow_id: str, request: Request):
    """Register a workflow as a hosted MCP server endpoint and return URL + bearer token.

    Calling this again rotates the token and recompiles if the workflow code changed.
    """
    try:
        reg = mcp_gateway.register(workflow_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.exception("Failed to deploy workflow %s as MCP", workflow_id)
        raise HTTPException(
            status_code=500, detail="Failed to deploy as MCP: {}".format(e)
        )

    base = _public_base_url(request)
    return {
        "workflow_id": reg.workflow_id,
        "url": "{base}/mcp/{wid}".format(base=base, wid=reg.workflow_id),
        "bearer_token": reg.bearer_token,
        "tool_name": reg.tool_name,
        "workflow_name": reg.workflow_name,
        "created_at": reg.created_at,
    }


@api_router.get("/workflow/mcp-info/{workflow_id}", tags=["MCP"])
async def get_mcp_info(workflow_id: str, request: Request):
    """Return existing MCP registration for a workflow (bearer token masked)."""
    reg = mcp_gateway.get_registration(workflow_id)
    if not reg:
        raise HTTPException(status_code=404, detail="Workflow is not deployed as MCP")

    base = _public_base_url(request)
    masked = (
        (reg.bearer_token[:4] + "…" + reg.bearer_token[-4:]) if reg.bearer_token else ""
    )
    return {
        "workflow_id": reg.workflow_id,
        "url": "{base}/mcp/{wid}".format(base=base, wid=reg.workflow_id),
        "bearer_token_masked": masked,
        "tool_name": reg.tool_name,
        "workflow_name": reg.workflow_name,
        "created_at": reg.created_at,
    }


@mcp_router.get("/{workflow_id}/health", tags=["MCP"])
@mcp_router.post("/{workflow_id}/health", tags=["MCP"])
async def mcp_health(workflow_id: str):
    """Liveness probe — does not require authentication."""
    reg = mcp_gateway.get_registration(workflow_id)
    return {
        "status": "ok" if reg else "unknown_workflow",
        "workflow_id": workflow_id,
        "deployed": reg is not None,
    }


@mcp_router.get("/{workflow_id}/tools", tags=["MCP"])
async def mcp_list_tools(
    workflow_id: str,
    authorization: Optional[str] = Header(None),
):
    """MCP tool discovery — Paradigm calls this to learn what tool to expose."""
    if not mcp_gateway.verify_bearer(workflow_id, authorization):
        raise HTTPException(status_code=401, detail="Invalid or missing bearer token")
    try:
        tool = mcp_gateway.tool_definition(workflow_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Workflow not deployed as MCP")
    return {"tools": [tool]}


@mcp_router.post("/{workflow_id}/tools/call", tags=["MCP"])
async def mcp_call_tool(
    workflow_id: str,
    body: MCPToolCallRequest,
    authorization: Optional[str] = Header(None),
):
    """MCP tool invocation — Paradigm POSTs ``{name, arguments}`` here."""
    if not mcp_gateway.verify_bearer(workflow_id, authorization):
        raise HTTPException(status_code=401, detail="Invalid or missing bearer token")

    reg = mcp_gateway.get_registration(workflow_id)
    if not reg:
        raise HTTPException(status_code=404, detail="Workflow not deployed as MCP")
    if body.name != reg.tool_name:
        raise HTTPException(
            status_code=404, detail="Unknown tool: {}".format(body.name)
        )

    try:
        result = await mcp_gateway.execute(workflow_id, body.arguments or {})
        # Match the MCP shape used by the http_server.py template.
        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(
                        result, ensure_ascii=False, default=str, indent=2
                    ),
                }
            ]
        }
    except Exception as e:
        logger.exception("MCP tool call failed for workflow %s", workflow_id)
        # Errors are returned as MCP-shaped responses so Paradigm can render them
        # rather than receiving a raw 500.
        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(
                        {"status": "failed", "error": str(e)},
                        ensure_ascii=False,
                        indent=2,
                    ),
                }
            ]
        }


# ============================================================================
# Web App Gateway
# ============================================================================
#
# These routes turn the running backend into a multi-tenant web-app server.
# Clicking "Deploy as Web App" registers the workflow with web_gateway and
# returns a public URL with a one-time access token. Visiting that URL sets a
# scoped cookie so subsequent fetches don't need the token in the URL.
#
# The downloadable workflow package is generated from the SAME registration —
# the live app and the ZIP are byte-equivalent on workflow code + UI config.

from fastapi import UploadFile, File
from fastapi.responses import HTMLResponse, JSONResponse

web_router = APIRouter()


def _public_origin(request: Request) -> str:
    """Return the externally reachable origin for this server (no /api suffix)."""
    if settings.public_base_url:
        return settings.public_base_url
    return str(request.base_url).rstrip("/")


def _slug_for(workflow_id: str) -> str:
    return workflow_id.replace("-", "")


@api_router.post("/workflow/deploy-web/{workflow_id}", tags=["Web App"])
async def deploy_workflow_as_web_app(workflow_id: str, request: Request):
    """Register a workflow as a hosted web app and return URL + access token.

    Re-clicking refreshes the cached code/UI config and rotates the token.
    """
    try:
        reg = await web_gateway.register(workflow_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.exception("Failed to deploy web app for %s", workflow_id)
        raise HTTPException(
            status_code=500, detail="Failed to deploy web app: {}".format(e)
        )

    origin = _public_origin(request)
    return {
        "workflow_id": reg.workflow_id,
        "url": "{origin}/app/{wid}/?token={tok}".format(
            origin=origin, wid=reg.workflow_id, tok=reg.access_token
        ),
        "url_no_token": "{origin}/app/{wid}/".format(
            origin=origin, wid=reg.workflow_id
        ),
        "access_token": reg.access_token,
        "workflow_name": reg.workflow_name,
        "workflow_description": reg.workflow_description,
        "ui_config_summary": {
            "requires_text_input": reg.ui_config.get("requires_text_input"),
            "requires_files": reg.ui_config.get("requires_files"),
            "file_count": len(reg.ui_config.get("files", []) or []),
        },
        "created_at": reg.created_at,
    }


@api_router.get("/workflow/web-info/{workflow_id}", tags=["Web App"])
async def get_web_info(workflow_id: str, request: Request):
    """Return existing web-app registration (token masked)."""
    reg = web_gateway.get_registration(workflow_id)
    if not reg:
        raise HTTPException(
            status_code=404, detail="Workflow is not deployed as web app"
        )
    origin = _public_origin(request)
    masked = (
        (reg.access_token[:4] + "…" + reg.access_token[-4:]) if reg.access_token else ""
    )
    return {
        "workflow_id": reg.workflow_id,
        "url_no_token": "{origin}/app/{wid}/".format(
            origin=origin, wid=reg.workflow_id
        ),
        "access_token_masked": masked,
        "workflow_name": reg.workflow_name,
        "workflow_description": reg.workflow_description,
        "created_at": reg.created_at,
    }


def _check_app_access(
    workflow_id: str, token: Optional[str], cookie_token: Optional[str]
) -> None:
    """Raise 401 if the request is not authorized for this app."""
    if not web_gateway.verify_access(workflow_id, token, cookie_token):
        raise HTTPException(status_code=401, detail="Invalid or missing access token")


@web_router.get("/{workflow_id}/health", tags=["Web App"])
@web_router.post("/{workflow_id}/health", tags=["Web App"])
async def web_health(workflow_id: str):
    """Liveness probe — does not require authentication."""
    reg = web_gateway.get_registration(workflow_id)
    return {
        "status": "ok" if reg else "unknown_workflow",
        "workflow_id": workflow_id,
        "deployed": reg is not None,
    }


@web_router.get("/{workflow_id}/", tags=["Web App"], response_class=HTMLResponse)
@web_router.get("/{workflow_id}", tags=["Web App"], response_class=HTMLResponse)
async def web_index(
    workflow_id: str,
    request: Request,
    token: Optional[str] = None,
):
    """Serve the runner template, set the per-app cookie when token is valid.

    First-load expects ``?token=<access_token>`` in the URL (from the deploy
    button). We validate it once, set a scoped cookie, and the rendered page's
    relative fetches authenticate automatically thereafter.
    """
    cookie_name = web_gateway.cookie_name(workflow_id)
    cookie_token = request.cookies.get(cookie_name)
    _check_app_access(workflow_id, token, cookie_token)

    reg = web_gateway.get_registration(workflow_id)  # checked above
    html = web_gateway.render_index_html(reg)
    response = HTMLResponse(content=html)
    # Persist the validated token so subsequent /config.json + /execute calls
    # don't need ?token= in every URL. Path scope keeps the cookie limited to
    # this one app.
    if token:
        response.set_cookie(
            key=cookie_name,
            value=token,
            max_age=30 * 24 * 3600,
            path="/app/{}".format(workflow_id),
            httponly=True,
            samesite="lax",
        )
    return response


@web_router.get("/{workflow_id}/config.json", tags=["Web App"])
async def web_config(
    workflow_id: str,
    request: Request,
    token: Optional[str] = None,
):
    cookie_name = web_gateway.cookie_name(workflow_id)
    cookie_token = request.cookies.get(cookie_name)
    _check_app_access(workflow_id, token, cookie_token)
    reg = web_gateway.get_registration(workflow_id)
    return JSONResponse(content=web_gateway.render_config_json(reg))


@web_router.post("/{workflow_id}/execute", tags=["Web App"])
async def web_execute(
    workflow_id: str,
    request: Request,
    user_input: str = Form(""),
    files: List[UploadFile] = File(default=[]),
    token: Optional[str] = None,
):
    cookie_name = web_gateway.cookie_name(workflow_id)
    cookie_token = request.cookies.get(cookie_name)
    _check_app_access(workflow_id, token, cookie_token)
    return await web_gateway.upload_and_execute(workflow_id, user_input, files)


@web_router.delete("/{workflow_id}/files/{file_id}", tags=["Web App"])
async def web_delete_file(
    workflow_id: str,
    file_id: int,
    request: Request,
    token: Optional[str] = None,
):
    cookie_name = web_gateway.cookie_name(workflow_id)
    cookie_token = request.cookies.get(cookie_name)
    _check_app_access(workflow_id, token, cookie_token)
    return await web_gateway.delete_uploaded_file(file_id)


# ============================================================================
# Saved Workflows (SQLite persistence)
# ============================================================================

# Initialize the SQLite schema once at import time so the table exists before
# the first request. Idempotent CREATE-IF-NOT-EXISTS — safe to call repeatedly.
try:
    storage_db.init_db()
except Exception as init_err:
    # On Vercel-style read-only filesystems the DB file can't be created. The
    # rest of the app must still come up; saved-workflow endpoints will then
    # surface errors per-call.
    logger.warning("Saved workflows DB init skipped: %s", init_err)


def _autosave_disabled(raw_request: Request) -> bool:
    """Honor the eval-runner opt-out so eval runs don't pollute the dev DB."""
    return raw_request.headers.get("X-Disable-Autosave", "").strip() == "1"


def _autosave_workflow(
    *,
    workflow_id: str,
    loaded_saved_workflow_id: Optional[str],
    attached_files,
    fallback_attached_file_ids: Optional[List[int]] = None,
    paradigm_tools_hash: Optional[str] = None,
) -> None:
    """Persist the just-completed run as a saved workflow. Best-effort.

    Shared by /execute-stream and /execute-with-evaluation. ``attached_files``
    accepts a list of pydantic AttachedFileRef objects (with ``id`` + ``filename``);
    when None, ``fallback_attached_file_ids`` is used to record IDs only.

    ``paradigm_tools_hash`` is the SDK-snapshot hash captured at run time; the
    hydrate endpoint compares it on re-run to detect drift (MR #5).
    """
    try:
        workflow = workflow_executor.get_workflow(workflow_id)
        plan = workflow_executor.get_workflow_plan(workflow_id)
        if not workflow or not plan:
            logger.warning(
                "Auto-save skipped: workflow %s missing plan or metadata", workflow_id
            )
            return

        # Persist only when every cell finished successfully. Failed runs are
        # explicitly out of scope per the issue.
        if not plan.cells:
            return
        if any(c.status != CellStatus.COMPLETED for c in plan.cells):
            logger.info(
                "Auto-save skipped for %s: not all cells completed (statuses=%s)",
                workflow_id,
                [
                    c.status.value if hasattr(c.status, "value") else c.status
                    for c in plan.cells
                ],
            )
            return

        files_payload = []
        if attached_files:
            files_payload = [
                {"id": f.id, "filename": f.filename} for f in attached_files
            ]
        elif fallback_attached_file_ids:
            # No filenames available — store IDs only so the saved record at
            # least preserves attachment count + identifiers for re-attach UX.
            files_payload = [
                {"id": fid, "filename": ""} for fid in fallback_attached_file_ids
            ]

        summary = saved_workflows_store.upsert(
            description=workflow.description,
            plan=plan.to_dict(),
            cells=[c.to_dict() for c in plan.cells],
            attached_files=files_payload,
            loaded_saved_workflow_id=loaded_saved_workflow_id,
            paradigm_tools_hash=paradigm_tools_hash,
            name=workflow.name,
        )
        logger.info(
            "Auto-saved workflow %s as saved id=%s", workflow_id, summary.get("id")
        )
    except Exception as save_err:
        # Auto-save must never break execution — log and move on.
        logger.warning("Auto-save failed for %s: %s", workflow_id, save_err)


@api_router.get(
    "/saved-workflows",
    response_model=List[SavedWorkflowSummary],
    tags=["Saved Workflows"],
)
async def list_saved_workflows(
    raw_request: Request,
    limit: int = saved_workflows_store.DEFAULT_LIST_LIMIT,
    offset: int = 0,
):
    """List saved workflows as summaries, newest-updated first.

    Gated on the same Paradigm API key as every other ``/api/*`` endpoint so an
    unauthenticated browser cannot enumerate or read stored workflows. The key
    only proves caller presence — multi-tenant scoping (via ``user_id``) is
    deferred to the auth work tracked separately.
    """
    get_paradigm_api_key(raw_request)
    try:
        return saved_workflows_store.list_summaries(limit=limit, offset=offset)
    except Exception as e:
        logger.error("Failed to list saved workflows: %s", e)
        raise HTTPException(status_code=500, detail="Failed to list saved workflows")


@api_router.get(
    "/saved-workflows/{saved_workflow_id}",
    response_model=SavedWorkflow,
    tags=["Saved Workflows"],
)
async def get_saved_workflow(saved_workflow_id: str, raw_request: Request):
    """Return the full saved record so the UI can rehydrate plan + cells."""
    get_paradigm_api_key(raw_request)
    record = saved_workflows_store.get(saved_workflow_id)
    if not record:
        raise HTTPException(status_code=404, detail="Saved workflow not found")
    return record


@api_router.patch("/saved-workflows/{saved_workflow_id}", tags=["Saved Workflows"])
async def rename_saved_workflow(
    saved_workflow_id: str,
    request: SavedWorkflowRenameRequest,
    raw_request: Request,
):
    """Inline-rename a saved workflow."""
    get_paradigm_api_key(raw_request)
    try:
        existed = saved_workflows_store.rename(saved_workflow_id, request.name)
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    if not existed:
        raise HTTPException(status_code=404, detail="Saved workflow not found")
    return {"success": True, "id": saved_workflow_id, "name": request.name}


@api_router.delete("/saved-workflows/{saved_workflow_id}", tags=["Saved Workflows"])
async def delete_saved_workflow(saved_workflow_id: str, raw_request: Request):
    """Hard-delete a saved workflow."""
    get_paradigm_api_key(raw_request)
    existed = saved_workflows_store.delete(saved_workflow_id)
    if not existed:
        raise HTTPException(status_code=404, detail="Saved workflow not found")
    return {"success": True, "id": saved_workflow_id}


@api_router.post(
    "/saved-workflows/{saved_workflow_id}/export-deployed-app",
    tags=["Saved Workflows"],
)
async def export_deployed_app(saved_workflow_id: str, raw_request: Request):
    """Export the saved workflow as a ready-to-deploy Django app tarball.

    Walks ``deployed-app-template/`` with Jinja2, vendors the workflow's
    combined code and the standalone Paradigm client into
    ``workflow_package/``, and streams the result back as ``.tar.gz``.

    Returns 404 if the saved workflow is gone, 400 if it has no
    runnable cells (run it once in the builder first).
    """
    get_paradigm_api_key(raw_request)

    if settings.disable_export_deployed_app:
        # Operator-controlled off-switch. Use this on shared/multi-user
        # builders where per-workflow ownership isn't yet enforced and a
        # caller with a valid Paradigm key could otherwise download any
        # other user's exported app source.
        raise HTTPException(
            status_code=403,
            detail="Deployed-app export is disabled on this server.",
        )

    if settings.is_vercel:
        # Same pattern as /workflow/generate-package: this builds a
        # multi-MB archive in /tmp and is best run locally.
        raise HTTPException(
            status_code=503,
            detail=(
                "Deployed-app export is only available in local development. "
                "Run the workflowbuilder locally to export."
            ),
        )

    record = saved_workflows_store.get(saved_workflow_id)
    if not record:
        raise HTTPException(status_code=404, detail="Saved workflow not found")

    try:
        from .exporter import build_deployed_app_tarball

        filename, buf = build_deployed_app_tarball(record)
    except ValueError as ve:
        # Surfaces "no cells" / "no generated code" / etc. — actionable
        # to the engineer, not a 500. ValueError messages here are
        # exporter-controlled (no user-supplied paths), safe to forward.
        raise HTTPException(status_code=400, detail=str(ve))
    except FileNotFoundError:
        # Template or vendored client missing on disk — server config
        # issue. Don't echo the path back: it leaks server filesystem
        # layout to any caller with a valid Paradigm key.
        logger.exception("Exporter file dependency missing")
        raise HTTPException(
            status_code=500,
            detail="Exporter dependency missing on the server; see server logs.",
        )
    except Exception:  # noqa: BLE001
        # Catch-all: tarfile errors, jinja2 UndefinedError, OSError on
        # tempdirs, etc. The exception message can include internal
        # paths or stack fragments — log it server-side, return a
        # generic message to the client.
        logger.exception("Failed to export deployed app for %s", saved_workflow_id)
        raise HTTPException(
            status_code=500,
            detail="Internal exporter error; see server logs for details.",
        )

    return StreamingResponse(
        buf,
        media_type="application/gzip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# Regex used by the cell-code static check on hydrate. Looks for
# attached_file_ids[<int>] and similar literal indexing patterns that hardcode a
# numeric Paradigm file ID. False positives are tolerated because we surface the
# finding as a non-blocking warning, not a failure.
_HARDCODED_FILE_ID_PATTERN = re.compile(r"\battached_file_ids\s*\[\s*(\d+)\s*\]")
_PARADIGM_FILE_ID_LITERAL_PATTERN = re.compile(r"\bfile_id\s*=\s*(\d{4,})\b")


def _scan_for_stale_file_id_literals(
    cells_data: List[Dict[str, Any]],
    attached_file_ids: List[int],
) -> List[HydrateWarning]:
    """Best-effort scan: flag cells whose generated_code references numeric file
    IDs that aren't in the request's ``attached_file_ids``.

    Pure heuristic — generated code can reference IDs through any number of
    expressions, so we only catch the two most common literal patterns. Anything
    we miss surfaces later as a Paradigm-side error during execution.
    """
    if not attached_file_ids:
        return []
    attached_set = {int(fid) for fid in attached_file_ids}
    warnings: List[HydrateWarning] = []
    for cell in cells_data:
        code = cell.get("generated_code") or ""
        if not code:
            continue
        for match in _PARADIGM_FILE_ID_LITERAL_PATTERN.finditer(code):
            literal = int(match.group(1))
            if literal not in attached_set:
                warnings.append(
                    HydrateWarning(
                        code="stale_file_id_literal",
                        message=(
                            f"Cell '{cell.get('name') or cell.get('id')}' references "
                            f"file_id={literal} which is not in attached_file_ids."
                        ),
                        cell_id=cell.get("id"),
                        detail={"literal": literal},
                    )
                )
    return warnings


@api_router.post(
    "/saved-workflows/{saved_workflow_id}/hydrate",
    response_model=HydrateResponse,
    tags=["Saved Workflows"],
)
async def hydrate_saved_workflow(
    saved_workflow_id: str,
    request: HydrateRequest,
    raw_request: Request,
):
    """Load a saved workflow into the in-memory store and return a fresh
    ``workflow_id`` ready for ``/execute-stream``.

    No LLM calls are made here — the saved plan + cell code are used verbatim.
    Validation chain (in order): existence (404) → schema_version (409 unless
    ``force``) → tools-hash (409 unless ``force``) → static stale-file-ID scan
    (warning only). On success, every cell is reset to READY with cleared
    ``output`` / ``execution_time`` / ``error`` and ``use_saved_code=True`` so
    the executor skips cell-gen entirely.

    Single-tenant only: ``saved_workflows_store.get`` does not filter by
    ``user_id``, matching the existing GET/PATCH/DELETE saved-workflow endpoints
    (see comment near ``list_saved_workflows``). Multi-tenant scoping is a
    deployment-level concern and must be added before this endpoint reaches a
    multi-tenant deployment, since hydrated code runs with the *caller's*
    Paradigm credentials.
    """
    get_paradigm_api_key(raw_request)

    record = saved_workflows_store.get(saved_workflow_id)
    if not record:
        raise HTTPException(status_code=404, detail="Saved workflow not found")

    warnings: List[HydrateWarning] = []
    blockers: List[Dict[str, Any]] = []

    # Schema-version gate. ``schema_version`` may be None for very old rows that
    # predate the column — treat that as legacy and only warn.
    saved_schema = record.get("schema_version")
    if saved_schema is None:
        warnings.append(
            HydrateWarning(
                code="legacy_schema_version_missing",
                message="Saved row predates schema_version tracking; hydrating best-effort.",
            )
        )
    elif saved_schema != storage_db.CURRENT_SCHEMA_VERSION:
        blockers.append(
            {
                "code": "schema_version_mismatch",
                "expected": storage_db.CURRENT_SCHEMA_VERSION,
                "got": saved_schema,
            }
        )

    # Tools-hash gate. Only enforced when *both* the request and the saved row
    # carry a hash; a missing client hash falls through silently so the legacy
    # CLI/UI flows still work, while a missing saved hash produces an advisory.
    saved_tools_hash = record.get("paradigm_tools_hash")
    client_tools_hash = request.paradigm_tools_hash
    if saved_tools_hash is None:
        warnings.append(
            HydrateWarning(
                code="legacy_tools_hash_missing",
                message="Saved row has no paradigm_tools_hash; drift cannot be detected.",
            )
        )
    elif client_tools_hash is not None and client_tools_hash != saved_tools_hash:
        blockers.append(
            {
                "code": "paradigm_tools_hash_mismatch",
                "expected": saved_tools_hash,
                "got": client_tools_hash,
            }
        )

    if blockers and not request.force:
        # 409 surfaces every blocker at once so the caller can decide whether to
        # retry with force=true or first re-discover their tool surface.
        raise HTTPException(status_code=409, detail={"blockers": blockers})

    # If force overrode the blockers, emit them as warnings on the response so
    # the client can still surface the override decision in the UI.
    if blockers and request.force:
        for b in blockers:
            warnings.append(
                HydrateWarning(
                    code=b["code"],
                    message="Forced through validation failure.",
                    detail=b,
                )
            )

    cells_data = record.get("cells") or []
    plan_data = record.get("plan") or {}

    # Defensive cap: the upsert path enforces a 5MB byte cap, but a corrupted /
    # imported row could still exceed in-memory comfort. Round-trip JSON to
    # measure actual payload size.
    try:
        payload_bytes = len(
            json.dumps({"plan": plan_data, "cells": cells_data}).encode("utf-8")
        )
    except (TypeError, ValueError) as enc_err:
        raise HTTPException(
            status_code=413,
            detail=f"Saved payload could not be re-serialized: {enc_err}",
        )
    if payload_bytes > saved_workflows_store.MAX_PAYLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Saved payload exceeds hydrate cap")

    warnings.extend(
        _scan_for_stale_file_id_literals(cells_data, request.attached_file_ids)
    )

    # Build the in-memory plan + workflow with status reset.
    try:
        plan = WorkflowPlan.from_dict(plan_data)
    except Exception as parse_err:
        raise HTTPException(
            status_code=500,
            detail=f"Saved plan could not be deserialized: {parse_err}",
        )

    workflow = Workflow(
        name=record.get("name"),
        description=record.get("description") or "",
        status="ready",
        context={"loaded_saved_workflow_id": saved_workflow_id},
    )
    plan.workflow_id = workflow.id

    # Reset every cell to READY with cleared execution state. ``use_saved_code``
    # is the load-bearing flag the executor consults to skip cell-gen.
    plan.cells = [WorkflowCell.from_dict(c) for c in cells_data]
    for cell in plan.cells:
        cell.workflow_id = workflow.id
        cell.status = CellStatus.READY
        cell.output = None
        cell.output_variables = None
        cell.execution_time = None
        cell.error = None
        cell.executed_at = None
        cell.evaluation_score = None
        cell.evaluation_attempts = 0
        cell.evaluation_history = None
        cell.use_saved_code = True

    plan.status = "ready"
    plan.current_cell_index = 0

    workflow_executor.store_workflow(workflow)
    workflow_executor.store_workflow_plan(workflow.id, plan)

    # Best-effort timestamp; failure here must never break a successful hydrate.
    try:
        saved_workflows_store.update_hydrated_at(saved_workflow_id)
    except Exception as touch_err:
        logger.warning(
            "Failed to update hydrated_at for %s: %s", saved_workflow_id, touch_err
        )

    cells_response = [
        CellResponse(
            id=cell.id,
            step_number=cell.step_number,
            name=cell.name,
            description=cell.description,
            layer=cell.layer,
            sublayer_index=cell.sublayer_index,
            display_step=cell.get_display_step(),
            depends_on=cell.depends_on,
            status=CellStatusEnum(cell.status.value),
            inputs_required=cell.inputs_required,
            outputs_produced=cell.outputs_produced,
            paradigm_tools_used=cell.paradigm_tools_used,
            generated_code=cell.generated_code,
            code_description=cell.code_description,
            success_criteria=cell.success_criteria,
            output=cell.output,
            output_variables=cell.output_variables,
            execution_time=cell.execution_time,
            executed_at=cell.executed_at,
            error=cell.error,
            evaluation_score=cell.evaluation_score,
            evaluation_attempts=cell.evaluation_attempts,
        )
        for cell in plan.cells
    ]

    plan_response = WorkflowPlanResponse(
        id=plan.id,
        total_cells=len(plan.cells),
        total_layers=plan.get_max_layer(),
        is_parallel=plan.is_parallel_workflow(),
        cells=cells_response,
        shared_context_schema=plan.shared_context_schema,
        status=plan.status,
    )

    return HydrateResponse(
        workflow_id=workflow.id,
        saved_workflow_id=saved_workflow_id,
        plan=plan_response,
        cells=cells_response,
        warnings=warnings,
    )


@api_router.get("/version", tags=["Health"])
async def get_app_version():
    """Build identifier for the running server. Stamped onto every bug
    report so we can pin down which commit a user hit."""
    return {"app_version": APP_VERSION}


@api_router.post(
    "/bug-report",
    response_model=BugReportResponse,
    tags=["Bug Reporter"],
)
async def submit_bug_report(req: BugReportRequest, raw_request: Request):
    """Open a GitLab issue from an in-app bug report.

    Auth: Paradigm API key (same dep as other gated routes).
    Rate-limited: 5 reports / hour / Paradigm-API-key.
    Returns the GitLab issue URL and iid on success."""
    api_key = get_paradigm_api_key(raw_request)

    if not settings.gitlab_token:
        raise HTTPException(
            status_code=503,
            detail="Bug reporter not configured on this server.",
        )

    # Bucket on (api_key, client_ip). With api_key alone, deployments that
    # use the server-side LIGHTON_API_KEY fallback would funnel every anon
    # caller into one shared bucket — one abuser would lock the endpoint
    # for everyone. Mixing in the client IP scopes the limit per caller.
    # XFF is honored only when the immediate ASGI peer is a trusted proxy
    # (see ``WB_TRUSTED_PROXY_CIDRS``); otherwise a hostile caller hitting
    # an internet-facing uvicorn could rotate the IP dimension at will.
    bucket_key = _cache_key(f"{api_key}|{_client_ip(raw_request)}")
    try:
        _bug_report_rate_limiter.check(bucket_key)
    except RateLimited as rl:
        raise HTTPException(
            status_code=429,
            detail="Too many bug reports; please slow down.",
            headers={"Retry-After": str(rl.retry_after_seconds)},
        )

    # Capture workflow state in-process (never re-enters HTTP).
    snapshot = workflow_state_snapshot(req.workflow_id) if req.workflow_id else None

    # Belt-and-suspenders redaction: env values + a few known patterns.
    extra_secrets = [
        s
        for s in [
            settings.lighton_api_key,
            settings.anthropic_api_key,
            settings.gitlab_token,
            api_key,
        ]
        if s
    ]
    redacted_req_dict = redact(req.model_dump(), extra_secrets)
    safe_req = BugReportRequest(**redacted_req_dict)
    redacted_snapshot = redact(snapshot, extra_secrets) if snapshot else None

    title = render_issue_title(safe_req)
    body = render_issue_body(safe_req, snapshot=redacted_snapshot)

    client = GitLabClient(
        base_url=settings.gitlab_base_url,
        project_path=settings.gitlab_project_path,
        token=settings.gitlab_token,
    )
    try:
        issue_url, issue_iid = await client.create_issue(
            title=title,
            body=body,
            labels=["bug", "from-bug-reporter"],
        )
    except GitLabError as e:
        logger.error(
            "GitLab issue creation failed: status=%s message=%s", e.status, e.message
        )
        raise HTTPException(
            status_code=502,
            detail=f"GitLab rejected the report (HTTP {e.status}). "
            "Please try again or contact the team.",
        )
    finally:
        await client.close()

    return BugReportResponse(issue_url=issue_url, issue_iid=issue_iid)


app.include_router(api_router, prefix="/api")
app.include_router(mcp_router, prefix="/mcp")
app.include_router(web_router, prefix="/app")


@app.exception_handler(Exception)
async def global_exception_handler(request, exc):
    """Return a consistent error response for unhandled exceptions."""
    logger.error(f"Unhandled exception: {str(exc)}")
    return ErrorResponse(
        error="Internal server error",
        details=str(exc) if settings.debug else None,
        timestamp=datetime.utcnow(),
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "api.main:app", host=settings.host, port=settings.port, reload=settings.debug
    )
