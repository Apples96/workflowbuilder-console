"""
Pydantic Models for API Request/Response Schemas

This module defines all the data models used for API request and response schemas.
It includes models for workflows, executions, file operations, and error handling.

Key Models:
    - WorkflowCreateRequest: For creating new workflows
    - WorkflowExecuteRequest: For executing workflows with user input
    - CellBasedWorkflowResponse: Cell-based workflow response format
    - File-related models: For file upload/management operations
    - Error models: Standard error response format

Features:
    - Pydantic validation and serialization
    - Type hints and field descriptions
    - Enum-based status management
    - DateTime handling with proper formatting
"""

from datetime import datetime
from typing import Optional, Dict, Any, List, Literal, Union
from pydantic import BaseModel, Field, model_validator
from enum import Enum

# ============================================================================
# Agent & Tool Discovery Models
# ============================================================================


class ParadigmAgent(BaseModel):
    """A Paradigm agent available to the user."""

    id: int = Field(..., description="Agent ID in Paradigm")
    name: str = Field(..., description="Agent name")
    description: Optional[str] = Field(None, description="Agent description")
    is_default: bool = Field(
        default=False, description="Whether this is the default agent"
    )


class DiscoveredTool(BaseModel):
    """A tool discovered from the Paradigm API (native or MCP)."""

    name: str = Field(..., description="Tool name")
    type: str = Field(..., description="Tool type: 'native' or 'mcp'")
    description: str = Field(default="", description="Tool description")
    require_document: Optional[bool] = Field(
        None, description="Whether the tool requires a document"
    )
    accepted_file_types: List[str] = Field(
        default_factory=list, description="Accepted file types"
    )
    mcp_server_name: Optional[str] = Field(
        None, description="MCP server name (for MCP tools)"
    )


class AgentDiscoveryResponse(BaseModel):
    """Response from agent/tool discovery."""

    agents: List[ParadigmAgent] = Field(
        default_factory=list, description="Available agents"
    )
    native_tools: List[DiscoveredTool] = Field(
        default_factory=list, description="Native Paradigm tools"
    )
    mcp_tools: List[DiscoveredTool] = Field(
        default_factory=list, description="MCP tools from connected servers"
    )
    paradigm_tools_hash: Optional[str] = Field(
        None,
        description=(
            "Canonical SHA-256 fingerprint of the discovered tool surface. The "
            "client echoes this on POST /saved-workflows/{id}/hydrate so the "
            "server can detect drift between save time and replay time."
        ),
    )


# ============================================================================
# Workflow Request/Response Models
# ============================================================================


class WorkflowCreateRequest(BaseModel):
    """
    Request model for creating a new workflow.

    Used when users want to create a workflow from a natural language description.
    The system will generate executable code based on the description and context.

    The optional output_example field allows users to provide an example of the
    desired output format to steer workflow generation toward specific formats
    (e.g., markdown tables, JSON structures, bullet lists).
    """

    description: str = Field(
        ...,
        description="Natural language description of the workflow",
        min_length=10,
        max_length=50000,
    )
    name: Optional[str] = Field(None, description="Optional name for the workflow")
    context: Optional[Dict[str, Any]] = Field(
        None, description="Additional context for code generation"
    )
    output_example: Optional[str] = Field(
        None,
        description="Optional example of the desired output format to guide workflow generation",
    )
    agent_id: Optional[int] = Field(
        None, description="Paradigm agent ID to use (determines available tools)"
    )


class WorkflowExecuteRequest(BaseModel):
    """
    Request model for executing an existing workflow.

    Contains the user input to process and optional file attachments.
    The workflow will be executed with this input and return results.
    """

    user_input: str = Field(
        ...,
        description="Input data to process through the workflow",
        min_length=1,
        max_length=10000,
    )
    attached_file_ids: Optional[List[int]] = Field(
        None, description="List of file IDs attached to this query", max_length=20
    )


class ErrorResponse(BaseModel):
    """
    Standard error response model.

    Used for consistent error formatting across all API endpoints.
    Includes timestamp for debugging and optional detailed error information.
    """

    error: str = Field(..., description="Error message")
    details: Optional[str] = Field(None, description="Additional error details")
    timestamp: datetime = Field(default_factory=datetime.utcnow)


class FileUploadResponse(BaseModel):
    """
    Response model for file upload operations.

    Contains file metadata from the Paradigm API after successful upload.
    Files are processed and indexed automatically for use in workflows.
    """

    id: int = Field(..., description="File ID in Paradigm")
    filename: str = Field(..., description="Original filename")
    # v3 (POST /api/v3/files) omits `bytes` and returns `size` instead; v2
    # returned `bytes`. Keep both optional so either response shape validates.
    bytes: Optional[int] = Field(default=None, description="File size in bytes (v2)")
    size: Optional[int] = Field(default=None, description="File size in bytes (v3)")
    status: str = Field(default="uploaded", description="Processing status")
    # v2 returned a Unix int; v3 returns an ISO date-time string.
    created_at: Optional[Union[int, str]] = Field(
        default=None, description="Creation timestamp (v2 int / v3 ISO string)"
    )
    purpose: Optional[str] = Field(default=None, description="File purpose (v2 only)")
    session_uuid: Optional[str] = Field(default=None, description="Upload session UUID")


class FileInfoResponse(BaseModel):
    """
    Response model for file information requests.

    Provides metadata about uploaded files and optionally their content.
    Used to check file status and retrieve file details.
    """

    id: int = Field(..., description="File ID")
    filename: str = Field(..., description="Filename")
    status: str = Field(..., description="Processing status")
    # v2 returned a Unix int; v3 returns an ISO date-time string. v3 also drops
    # `purpose` and reports byte size as `size`, so these are all optional.
    created_at: Optional[Union[int, str]] = Field(
        default=None, description="Creation timestamp (v2 int / v3 ISO string)"
    )
    purpose: Optional[str] = Field(default=None, description="File purpose (v2 only)")
    size: Optional[int] = Field(default=None, description="File size in bytes (v3)")
    content: Optional[str] = Field(None, description="File content if requested")


class DescriptionDocument(BaseModel):
    """
    A workflow-description document uploaded in place of typed text.

    The user uploads a file (PDF, Word, txt, or md) whose contents describe the
    workflow. The server turns it into Claude content blocks at the enhance step
    so the enhancer reads it natively — preserving tables/graphs for PDF/Word.
    ``media_type`` is derived server-side from the filename extension, never
    trusted from the client.
    """

    filename: str = Field(
        ..., description="Original filename, including extension (used to dispatch)"
    )
    content_base64: str = Field(
        ..., description="Base64-encoded raw bytes of the uploaded file"
    )


class WorkflowDescriptionEnhanceRequest(BaseModel):
    """
    Request model for enhancing workflow descriptions.

    Takes a raw natural language description and uses AI to enhance it
    into a more detailed and actionable workflow specification.

    The description may be supplied either as typed text (``description``) or as
    an uploaded document (``description_document``) — exactly one of the two must
    be present. The optional output_example field allows users to provide an
    example of the desired output format to guide the enhancement process.
    """

    description: Optional[str] = Field(
        None, description="Raw natural language workflow description (typed text)"
    )
    description_document: Optional[DescriptionDocument] = Field(
        None,
        description="Uploaded document describing the workflow, as an alternative "
        "to typed text",
    )
    output_example: Optional[str] = Field(
        None,
        description="Optional example of the desired output format to guide enhancement",
    )

    @model_validator(mode="after")
    def _exactly_one_source(self) -> "WorkflowDescriptionEnhanceRequest":
        """Fail loudly unless exactly one description source is provided.

        Both-or-neither is a caller bug, not something to paper over with a
        silent default — the enhancer needs precisely one input to read.
        """
        has_text = bool(self.description and self.description.strip())
        has_doc = self.description_document is not None
        if has_text == has_doc:
            raise ValueError(
                "Provide exactly one of 'description' (non-empty text) or "
                "'description_document'."
            )
        return self


class WorkflowDescriptionEnhanceResponse(BaseModel):
    """
    Response model for workflow description enhancement.

    Contains the enhanced description along with questions and warnings
    to help users refine their workflow specifications.
    """

    enhanced_description: str = Field(
        ..., description="Enhanced and detailed workflow description"
    )
    questions: List[str] = Field(
        default_factory=list, description="Questions to clarify workflow requirements"
    )
    warnings: List[str] = Field(
        default_factory=list,
        description="Warnings about tool limitations or requirements",
    )


# ============================================================================
# Cell-Based Workflow Models
# ============================================================================


class CellStatusEnum(str, Enum):
    """
    Enumeration of cell execution status values for API responses.

    States:
        PENDING: Cell not yet generated or executed
        GENERATING: Code is being generated by Claude
        READY: Code generated, ready to execute
        EXECUTING: Cell is currently running
        COMPLETED: Cell finished successfully
        FAILED: Cell execution failed
        SKIPPED: Cell was skipped due to earlier failure
    """

    PENDING = "pending"
    GENERATING = "generating"
    READY = "ready"
    EXECUTING = "executing"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"


class CellResponse(BaseModel):
    """
    Response model for a single workflow cell.

    Represents one discrete step in a cell-based workflow,
    including its definition, status, and execution results.
    Supports parallel execution via layer-based structure.
    """

    id: str = Field(..., description="Unique cell identifier")
    step_number: int = Field(
        ..., description="Sequential position in workflow (1-indexed)"
    )
    name: str = Field(..., description="Short descriptive name")
    description: str = Field(..., description="What this cell does")
    # Parallelization fields
    layer: int = Field(
        default=1,
        description="Execution layer (1, 2, 3...) - cells in same layer run in parallel",
    )
    sublayer_index: int = Field(
        default=1,
        description="Position within layer (1, 2, 3...) for display as X.1, X.2",
    )
    display_step: Optional[str] = Field(
        None, description="Display step number like '2.1', '2.3'"
    )
    depends_on: List[str] = Field(
        default_factory=list, description="Step numbers this cell depends on for data"
    )
    status: CellStatusEnum = Field(..., description="Current cell status")
    inputs_required: List[str] = Field(
        default_factory=list, description="Variable names needed from previous cells"
    )
    outputs_produced: List[str] = Field(
        default_factory=list, description="Variable names this cell produces"
    )
    paradigm_tools_used: List[str] = Field(
        default_factory=list, description="Paradigm API tools used"
    )
    generated_code: Optional[str] = Field(
        None, description="Generated Python code for this cell"
    )
    code_description: Optional[str] = Field(
        None, description="Human-readable explanation of what the code does"
    )
    success_criteria: Optional[str] = Field(
        None, description="User-editable criteria for LLM validation"
    )
    output: Optional[str] = Field(
        None, description="Human-readable output after execution"
    )
    output_variables: Optional[Dict[str, Any]] = Field(
        None, description="Variables produced by this cell"
    )
    execution_time: Optional[float] = Field(
        None, description="Time taken to execute in seconds"
    )
    executed_at: Optional[datetime] = Field(
        None, description="Timestamp of the most recent execution, in UTC"
    )
    error: Optional[str] = Field(None, description="Error message if cell failed")
    evaluation_score: Optional[float] = Field(
        None, description="Quality score from evaluator (0.0-1.0)"
    )
    evaluation_attempts: int = Field(
        default=0, description="Number of evaluation retry attempts"
    )


class WorkflowPlanResponse(BaseModel):
    """
    Response model for a workflow plan.

    Contains the sequence of cells that make up the workflow,
    along with the shared context schema defining data flow.
    Supports parallel execution via layer-based structure.
    """

    id: str = Field(..., description="Unique plan identifier")
    total_cells: int = Field(..., description="Total number of cells in the plan")
    total_layers: int = Field(default=1, description="Total number of execution layers")
    is_parallel: bool = Field(
        default=False, description="Whether this plan has parallel layers"
    )
    cells: List[CellResponse] = Field(
        default_factory=list, description="List of workflow cells"
    )
    shared_context_schema: Dict[str, str] = Field(
        default_factory=dict, description="Variable name to type description mapping"
    )
    status: str = Field(..., description="Current plan status")


class CellBasedWorkflowResponse(BaseModel):
    """
    Response model for cell-based workflows.

    Extended workflow response that includes the plan and cells
    for step-by-step execution visibility.
    """

    id: str = Field(..., description="Unique workflow identifier")
    name: Optional[str] = Field(None, description="Workflow name")
    description: str = Field(..., description="Workflow description")
    status: str = Field(..., description="Current workflow status")
    execution_mode: str = Field(
        default="cell_based", description="Execution mode: cell_based or monolithic"
    )
    plan: Optional[WorkflowPlanResponse] = Field(
        None, description="Workflow plan with cell definitions"
    )
    cells: Optional[List[CellResponse]] = Field(
        None, description="List of workflow cells"
    )
    generated_code: Optional[str] = Field(
        None, description="Full generated code (for monolithic mode)"
    )
    created_at: datetime = Field(..., description="Creation timestamp")
    updated_at: datetime = Field(..., description="Last update timestamp")
    error: Optional[str] = Field(None, description="Error message if failed")


class AttachedFileRef(BaseModel):
    """File reference paired with its display filename, for snapshotting in saved workflows."""

    id: int = Field(..., description="Paradigm file ID")
    filename: str = Field(
        ..., description="Original filename, used for the re-attach prompt on stale IDs"
    )


class CellBasedExecuteRequest(BaseModel):
    """
    Request model for executing a cell-based workflow.

    Similar to WorkflowExecuteRequest but explicitly for cell-based execution
    with streaming response.

    ``loaded_saved_workflow_id`` and ``attached_files`` only matter for the
    auto-save hook: when the run completes successfully, the backend persists
    the run as a saved workflow. ``loaded_saved_workflow_id`` distinguishes a
    re-run of an existing saved workflow (refresh timestamps) from a fresh save
    (insert new row). ``attached_files`` carries filenames so the saved record
    can prompt re-attach when the original Paradigm file IDs go stale.
    """

    user_input: str = Field(
        ..., description="Input data to process through the workflow"
    )
    attached_file_ids: Optional[List[int]] = Field(
        None, description="List of file IDs attached to this query"
    )
    stream: bool = Field(default=True, description="Whether to stream results via SSE")
    loaded_saved_workflow_id: Optional[str] = Field(
        None,
        description="If this run was loaded from a saved workflow, its id (drives upsert vs insert)",
    )
    attached_files: Optional[List[AttachedFileRef]] = Field(
        None,
        description="File ID + filename pairs to snapshot in the saved workflow record",
    )


class RunAndDeployRequest(BaseModel):
    """Programmatic trigger to run a workflow to completion and auto-deploy.

    Designed for external apps (e.g., the synthetic-workflow site) that want
    the Workflow Builder to own the full execute + deploy lifecycle so the
    caller can fire-and-forget. The endpoint returns 202 immediately; poll
    ``/api/workflows/{id}/deploy-status`` until ``status`` reaches a terminal
    state.
    """

    user_input: str = Field(
        ..., description="Input prompt fed to the workflow execution"
    )
    attached_file_ids: Optional[List[int]] = Field(
        None, description="Paradigm file IDs to attach as the run input"
    )
    attached_files: Optional[List[AttachedFileRef]] = Field(
        None,
        description="File ID + filename pairs forwarded to auto-save (preserves filenames)",
    )
    loaded_saved_workflow_id: Optional[str] = Field(
        None,
        description="If re-running an existing saved workflow, its id (drives upsert vs insert)",
    )


class RunAndDeployAck(BaseModel):
    """202 response from ``/run-and-deploy`` — the deploy job has been queued."""

    workflow_id: str = Field(..., description="ID of the workflow being deployed")
    status: Literal["running", "completed", "failed"] = Field(
        ..., description='Current job status; usually "running"'
    )
    started_at: str = Field(..., description="ISO8601 UTC timestamp the job was queued")
    status_url: str = Field(..., description="Relative URL to poll for completion")
    message: Optional[str] = Field(
        None, description="Human-readable note (e.g. when a duplicate trigger no-ops)"
    )


class BuildAck(BaseModel):
    """202 ack from ``POST /api/workflows/build``.

    Same shape as :class:`RunAndDeployAck` plus a ``phase`` field. External
    callers (e.g. synthetic-workflow.lighton.ai) poll ``status_url`` until
    ``status`` reaches a terminal state.
    """

    workflow_id: str = Field(
        ..., description="ID of the workflow being built (pre-allocated)"
    )
    status: Literal["running", "completed", "failed"] = Field(
        ..., description='Current job status; usually "running"'
    )
    phase: Literal[
        "enhancing",
        "planning",
        "uploading_files",
        "executing",
        "deploying",
        "completed",
        "failed",
    ] = Field(..., description="Pipeline phase the job is in")
    started_at: str = Field(..., description="ISO8601 UTC timestamp the job was queued")
    status_url: str = Field(..., description="Relative URL to poll for completion")


class DeployJobStatusResponse(BaseModel):
    """Snapshot of a run-and-deploy job's current state.

    URL/token fields are populated only once ``status == "completed"``;
    ``error`` is populated only when ``status == "failed"``.
    """

    workflow_id: str = Field(..., description="Workflow ID this job belongs to")
    status: Literal["running", "completed", "failed"] = Field(
        ..., description='"running" | "completed" | "failed"'
    )
    started_at: str = Field(
        ..., description="ISO8601 UTC timestamp when execution began"
    )
    completed_at: Optional[str] = Field(
        None,
        description="ISO8601 UTC timestamp when execution ended (success or failure)",
    )
    cells_completed: int = Field(
        0, description="Number of cells that have completed so far"
    )
    total_cells: int = Field(0, description="Total number of cells in the plan")
    last_event_type: Optional[str] = Field(
        None, description="Most recent SSE event type emitted by the cell executor"
    )
    error: Optional[str] = Field(
        None, description="Failure reason, when status == failed"
    )
    web_url: Optional[str] = Field(
        None, description="Live web app URL with embedded access token"
    )
    web_url_no_token: Optional[str] = Field(
        None, description="Live web app URL without token (cookie-based access)"
    )
    web_access_token: Optional[str] = Field(
        None, description="Bearer token granting access to the live web app"
    )
    web_workflow_name: Optional[str] = Field(
        None, description="Display name shown in the live web app"
    )
    web_workflow_description: Optional[str] = Field(
        None, description="Simple end-user description shown in the live web app"
    )
    mcp_url: Optional[str] = Field(None, description="MCP-over-HTTP endpoint URL")
    mcp_bearer_token: Optional[str] = Field(
        None, description="MCP bearer token (Authorization: Bearer ...)"
    )
    mcp_tool_name: Optional[str] = Field(
        None, description="Slugified MCP tool name advertised by the server"
    )

    # ------------------------------------------------------------------
    # /workflows/build pipeline fields (additive — /run-and-deploy callers
    # leave these at defaults so existing JSON shape is unchanged).
    # ------------------------------------------------------------------
    phase: str = Field(
        default="running",
        description=(
            'Pipeline phase: "enhancing" | "planning" | "uploading_files" '
            '| "executing" | "deploying" | "completed" | "failed". '
            'Always "running" for legacy /run-and-deploy jobs that predate this field.'
        ),
    )
    enhancement_questions: List[str] = Field(
        default_factory=list,
        description="Advisory questions raised by the enhancer; never blocks.",
    )
    enhancement_warnings: List[str] = Field(
        default_factory=list,
        description="Warnings raised by the enhancer; blocks the build unless force=true.",
    )
    files_uploaded: int = Field(
        default=0, description="Runtime files uploaded to Paradigm so far"
    )
    files_total: int = Field(default=0, description="Total runtime files to upload")
    plan_total_cells: int = Field(
        default=0,
        description="Number of cells the planner produced (mirrors total_cells once planning completes)",
    )


class SavedWorkflowSummary(BaseModel):
    """List-row representation of a saved workflow for the sidebar panel."""

    id: str = Field(..., description="Saved workflow id (UUID)")
    name: str = Field(..., description="Display name (auto-generated, user-renameable)")
    description_preview: str = Field(
        ..., description="Single-line preview of the description"
    )
    last_run_at: str = Field(
        ..., description="ISO8601 timestamp of the last successful run"
    )
    updated_at: str = Field(
        ..., description="ISO8601 timestamp of the last metadata change"
    )


class SavedWorkflow(BaseModel):
    """Full saved-workflow record returned on load (rehydrates the UI)."""

    id: str = Field(..., description="Saved workflow id (UUID)")
    user_id: Optional[str] = Field(
        None, description="Reserved for multi-tenant; nullable today"
    )
    name: str = Field(..., description="Display name")
    description: str = Field(
        ..., description="Original natural-language workflow description"
    )
    plan: Dict[str, Any] = Field(
        ..., description="WorkflowPlan as a dict (rehydrates currentWorkflowPlan)"
    )
    cells: List[Dict[str, Any]] = Field(
        ..., description="Cells with generated code (rehydrates currentCells)"
    )
    attached_files: List[AttachedFileRef] = Field(
        default_factory=list,
        description="File IDs + filenames captured at the time of the successful run",
    )
    last_run_at: str = Field(
        ..., description="ISO8601 timestamp of the last successful run"
    )
    created_at: str = Field(
        ..., description="ISO8601 timestamp of the original successful run"
    )
    updated_at: str = Field(
        ..., description="ISO8601 timestamp of the last metadata change"
    )
    schema_version: Optional[int] = Field(
        None, description="Storage schema version of the saved row"
    )
    paradigm_tools_hash: Optional[str] = Field(
        None,
        description="Hash of the Paradigm tool surface at create time; drives the hydrate drift gate",
    )
    hydrated_at: Optional[str] = Field(
        None,
        description="ISO8601 timestamp of the most recent hydrate, or None if never hydrated",
    )


class SavedWorkflowRenameRequest(BaseModel):
    """Inline rename payload for a saved workflow."""

    name: str = Field(..., description="New display name", min_length=1, max_length=200)


# ============================================================================
# Hydrate (re-run saved workflow without re-generating plan/cells)
# ============================================================================


class HydrateRequest(BaseModel):
    """Body for ``POST /api/saved-workflows/{id}/hydrate``.

    The saved record holds the plan + cells; the caller still needs to re-attach
    files (Paradigm file IDs are not bound to the saved row's lifetime) and may
    optionally pass the tool-set hash they observed at create time so the server
    can detect SDK drift since the original run.
    """

    attached_file_ids: List[int] = Field(
        default_factory=list,
        description="Paradigm file IDs to re-attach for this hydrate/run",
        max_length=20,
    )
    paradigm_tools_hash: Optional[str] = Field(
        None,
        description=(
            "Client-observed tool-set hash from the original create call; server "
            "compares to the hash on the saved row and returns 409 on mismatch."
        ),
    )
    force: bool = Field(
        default=False,
        description="Bypass schema_version / tools-hash mismatches (warnings only).",
    )


class HydrateWarning(BaseModel):
    """Non-blocking advisory emitted during hydrate validation."""

    code: str = Field(
        ..., description="Stable warning code (e.g. 'stale_file_id_literal')"
    )
    message: str = Field(..., description="Human-readable explanation")
    cell_id: Optional[str] = Field(
        None, description="Cell the warning applies to, if any"
    )
    detail: Optional[Dict[str, Any]] = Field(
        None, description="Structured payload for the warning"
    )


class HydrateResponse(BaseModel):
    """Result of a successful hydrate. ``workflow_id`` is the fresh in-memory id
    the caller should pass to ``/workflows/{workflow_id}/execute-stream``."""

    workflow_id: str = Field(
        ..., description="Fresh in-memory workflow id (distinct from saved_workflow_id)"
    )
    saved_workflow_id: str = Field(
        ..., description="The id of the saved workflow that was hydrated"
    )
    plan: WorkflowPlanResponse = Field(
        ..., description="Plan rehydrated from the saved snapshot"
    )
    cells: List[CellResponse] = Field(
        default_factory=list, description="Cells rehydrated from the saved snapshot"
    )
    warnings: List[HydrateWarning] = Field(
        default_factory=list,
        description="Non-blocking advisories surfaced during validation",
    )


class ExampleInput(BaseModel):
    """
    Input for a single example in multi-example execution.

    Each example has its own user input and optional file attachments.
    """

    id: Optional[str] = Field(None, description="Optional identifier for this example")
    user_input: str = Field(..., description="User input for this example")
    attached_file_ids: Optional[List[int]] = Field(
        None, description="File IDs for this example"
    )


class ExecuteWithEvaluationRequest(BaseModel):
    """
    Request model for executing a workflow with LLM-as-judge evaluation.

    Uses the smoke test approach:
    1. Execute first example and evaluate the output
    2. If evaluation fails, fix code and retry (up to 5 times)
    3. Once evaluation passes, run remaining examples

    This ensures code quality before running all examples.
    """

    examples: List[ExampleInput] = Field(
        ...,
        description="List of example inputs to run through the workflow",
        min_length=1,
    )
    loaded_saved_workflow_id: Optional[str] = Field(
        None,
        description="If this run was loaded from a saved workflow, its id (drives upsert vs insert in auto-save)",
    )
    attached_files: Optional[List[AttachedFileRef]] = Field(
        None,
        description="File ID + filename pairs to snapshot in the saved workflow record",
    )


class CellFeedbackRequest(BaseModel):
    """
    Request model for submitting feedback on a cell's generated code.

    Used when users want to provide feedback and request changes to
    a cell's generated code. The system will regenerate the code
    incorporating the feedback.
    """

    feedback: str = Field(
        ..., description="User feedback describing desired changes to the cell code"
    )


class SuccessCriteriaRequest(BaseModel):
    """
    Request model for updating a cell's success criteria.

    Used when users want to edit the validation criteria for a cell's output.
    After updating, the cell will be reset and re-executed with the new criteria.
    """

    success_criteria: str = Field(
        ..., description="Custom success criteria for LLM validation"
    )


class CellExecuteSingleRequest(BaseModel):
    """
    Request model for executing a single cell with specific input.

    Used for cell-by-cell execution where each cell runs for all examples
    before moving to the next cell.
    """

    user_input: str = Field(..., description="User query for this execution")
    attached_file_ids: Optional[List[int]] = Field(
        None, description="Optional list of file IDs"
    )
    execution_context: Optional[Dict[str, Any]] = Field(
        None, description="Context from previous cells"
    )


# ============================================================================
# Bug Reporter Models
# ============================================================================


class ConsoleError(BaseModel):
    """One captured browser console error or unhandled rejection."""

    ts: str = Field(..., max_length=40)
    message: str = Field(..., max_length=4000)
    stack: Optional[str] = Field(None, max_length=8000)


class NetworkFailure(BaseModel):
    """One captured failed fetch — non-2xx response or thrown error."""

    ts: str = Field(..., max_length=40)
    method: str = Field(..., max_length=10)
    url: str = Field(..., max_length=2000)
    status: int
    response_excerpt: str = Field("", max_length=2000)


class BugReportEnv(BaseModel):
    """Browser + app environment at the moment the user filed the report."""

    url: str = Field(..., max_length=2000)
    user_agent: str = Field(..., max_length=500)
    viewport: str = Field(..., max_length=20)
    app_version: str = Field(..., max_length=80)
    timestamp_iso: str = Field(..., max_length=40)


class BugReportRequest(BaseModel):
    """Payload posted from the frontend bug-reporter modal."""

    title: Optional[str] = Field(None, max_length=200)
    description: str = Field(..., min_length=10, max_length=10000)
    workflow_id: Optional[str] = Field(None, max_length=100)
    console_errors: List[ConsoleError] = Field(default_factory=list, max_length=20)
    network_failures: List[NetworkFailure] = Field(default_factory=list, max_length=10)
    env: BugReportEnv


class BugReportResponse(BaseModel):
    """Returned to the frontend on successful issue creation."""

    issue_url: str
    issue_iid: int
