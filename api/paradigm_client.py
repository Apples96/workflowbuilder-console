"""
Unified Paradigm API Client

This module provides a unified client for LightOn Paradigm API with dual configuration support:
- Constructor parameters (for standalone/package use)
- Settings fallback (for integrated use within the main application)

Features:
    - v2 API methods: file operations, document search, analysis, chunks
    - v3 Agent API methods: unified query interface with agent_query
    - Session reuse for 5x performance improvement
    - Comprehensive error handling and logging

Usage (Integrated - settings fallback):
    from .paradigm_client import ParadigmClient, paradigm_client

    # Use the pre-configured global instance
    result = await paradigm_client.agent_query("Search for invoices", file_ids=[123])

    # Or create your own with settings fallback
    client = ParadigmClient()  # Uses settings.lighton_api_key

Usage (Standalone - explicit config):
    client = ParadigmClient(
        api_key="your-api-key",
        base_url="https://paradigm.lighton.ai"
    )
"""

import aiohttp
import asyncio
import json
import logging
from typing import Optional, List, Dict, Any

# Try to import settings for fallback configuration
try:
    from .config import settings

    HAS_SETTINGS = True
except ImportError:
    HAS_SETTINGS = False
    settings = None

# Try to import retry logic
try:
    from .clients.retry import call_with_retry

    HAS_RETRY = True
except ImportError:
    HAS_RETRY = False

logger = logging.getLogger(__name__)


# ============================================================================
# HELPER FUNCTIONS
# ============================================================================


def _extract_v3_answer(response: Dict[str, Any]) -> str:
    """
    Extract the final text answer from a v3 Agent API response.

    The v3 response format is:
    {
        "messages": [
            {"role": "user", "parts": [...]},
            {"role": "assistant", "parts": [
                {"type": "tool_call", ...},
                {"type": "reasoning", ...},
                {"type": "text", "text": "Final answer here"}
            ]}
        ]
    }

    Args:
        response: The v3 API response dictionary

    Returns:
        str: The extracted text answer, or empty string if not found
    """
    messages = response.get("messages", [])
    if not messages:
        return ""

    # Get the last message (assistant response)
    last_message = messages[-1]
    parts = last_message.get("parts", [])

    # Search for text parts from the end (final answer is usually last)
    for part in reversed(parts):
        if part.get("type") == "text":
            return part.get("text", "")

    return ""


# ============================================================================
# PARADIGM CLIENT CLASS
# ============================================================================


class ParadigmClient:
    """
    Unified Paradigm API client with session reuse optimization.

    Supports dual configuration:
    - Pass api_key/base_url in constructor for standalone use
    - Leave them None to use settings fallback (integrated use)

    Performance: Uses session reuse for 5.55x speed improvement over creating
    new connections for each request.

    Attributes:
        api_key (str): Paradigm API authentication key
        base_url (str): The Paradigm API base URL
        v3_base_url (str): The v3 Agent API base URL
        chat_setting_id (int): Agent settings ID for v3 API
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        v3_base_url: Optional[str] = None,
        chat_setting_id: Optional[int] = None,
        agent_id: Optional[int] = None,
        workspace_id: Optional[int] = None,
    ):
        """
        Initialize the Paradigm client.

        Args:
            api_key: API key (falls back to settings.lighton_api_key if None)
            base_url: The Paradigm API address for v2 endpoints (falls back to
                settings.lighton_base_url, which is env-driven via
                LIGHTON_BASE_URL)
            v3_base_url: The v3 Agent API base URL (defaults to base_url)
            chat_setting_id: Agent settings ID (falls back to settings if None)
            agent_id: Agent ID (preferred over chat_setting_id per Paradigm deprecation)
            workspace_id: Target workspace for file uploads. None/0 means
                auto-discover the caller's personal workspace at upload time
                (falls back to settings.lighton_workspace_id when set).
        """
        # Use provided values or fall back to settings
        if api_key:
            self.api_key = api_key
        elif HAS_SETTINGS and settings:
            self.api_key = settings.lighton_api_key
        else:
            raise ValueError("api_key is required when settings are not available")

        # Resolve base_url through settings so env vars (LIGHTON_BASE_URL) take
        # effect for callers that don't pass an explicit URL — e.g. the
        # ParadigmClient(api_key=api_key) usages in api/main.py for file
        # upload, chunks, etc.
        if base_url:
            self.base_url = base_url
        elif HAS_SETTINGS and settings:
            self.base_url = settings.lighton_base_url
        else:
            self.base_url = "https://paradigm.lighton.ai"

        if v3_base_url:
            self.v3_base_url = v3_base_url
        elif HAS_SETTINGS and settings:
            self.v3_base_url = settings.lighton_v3_base_url
        else:
            self.v3_base_url = base_url

        # 0 / None on both means: omit from the v3 payload so Paradigm uses
        # the company's default agent (derived from LIGHTON_API_KEY). Avoids
        # baking in environment-specific IDs (the old `160` default was
        # prod-only and 400'd on pre-prod).
        if chat_setting_id is not None:
            self.chat_setting_id = chat_setting_id
        elif HAS_SETTINGS and settings:
            self.chat_setting_id = settings.lighton_chat_setting_id
        else:
            self.chat_setting_id = 0

        # agent_id is preferred over chat_setting_id (Paradigm deprecated chat_setting_id)
        if agent_id is not None and agent_id > 0:
            self.agent_id = agent_id
        elif HAS_SETTINGS and settings and getattr(settings, "lighton_agent_id", 0) > 0:
            self.agent_id = settings.lighton_agent_id
        else:
            self.agent_id = (
                None  # Will fall back to chat_setting_id or to Paradigm default
            )

        # v3 Agent API endpoint path
        if HAS_SETTINGS and settings:
            self.v3_agent_endpoint = settings.lighton_v3_agent_endpoint
        else:
            self.v3_agent_endpoint = "/api/v3/threads/turns"

        # Target workspace for v3 file uploads. A positive value (arg or
        # LIGHTON_WORKSPACE_ID) pins a specific workspace; None means
        # auto-discover the caller's personal workspace on first upload.
        if workspace_id is not None and workspace_id > 0:
            self.workspace_id: Optional[int] = workspace_id
        elif (
            HAS_SETTINGS
            and settings
            and getattr(settings, "lighton_workspace_id", 0) > 0
        ):
            self.workspace_id = settings.lighton_workspace_id
        else:
            self.workspace_id = None
        self._personal_workspace_id: Optional[int] = None

        self._session: Optional[aiohttp.ClientSession] = None
        logger.info(f"✅ ParadigmClient initialized: {base_url}")

    def _get_headers(self) -> Dict[str, str]:
        """Get standard headers for Paradigm API requests."""
        return {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }

    async def _get_session(self) -> aiohttp.ClientSession:
        """
        Get or create the shared aiohttp session for performance.

        Reusing the same session across multiple requests provides 5.55x performance
        improvement by avoiding connection setup overhead on every call.

        Returns:
            aiohttp.ClientSession: The shared HTTP session
        """
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
            logger.debug("🔌 Created new aiohttp session")
        return self._session

    async def close(self):
        """
        Close the shared aiohttp session and free resources.

        IMPORTANT: Always call this method when done with the client.
        """
        if self._session and not self._session.closed:
            await self._session.close()
            logger.debug("🔌 Closed aiohttp session")
            self._session = None

    # =========================================================================
    # v3 AGENT API METHODS (Primary Interface)
    # =========================================================================

    async def agent_query(
        self,
        query: str,
        file_ids: Optional[List[int]] = None,
        force_tool: Optional[str] = None,
        workspace_ids: Optional[List[int]] = None,
        private_scope: bool = True,
        company_scope: bool = False,
        model: Optional[str] = None,
        chat_setting_id: Optional[int] = None,
        timeout: Optional[int] = None,
        max_retries: int = 3,
        response_format: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Unified v3 Agent API - the primary interface for Paradigm queries.

        Uses the /api/v3/threads/turns endpoint which combines thread creation
        and turn creation in a single request. Includes automatic retry logic
        for transient failures.

        Args:
            query: The query or instruction for the agent
            file_ids: Optional list of file IDs to work with
            force_tool: Optional tool to force: "document_search" or "document_analysis"
            workspace_ids: Optional list of workspace IDs to search
            private_scope: Include user's private workspace (default True)
            company_scope: Include company's workspace (default False)
            model: The model to use (default: "alfred-ft5")
            chat_setting_id: Agent settings ID (uses instance default if not provided)
            timeout: Request timeout in seconds (default: 300)
            max_retries: Maximum number of retry attempts for transient failures (default: 3)
            response_format: Optional JSON schema to enforce structured output format.
                Example: {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}

        Returns:
            dict: Full v3 API response

        Raises:
            Exception: If API call fails or returns an error
        """
        # Resolve defaults from config or hardcoded fallbacks
        if model is None:
            model = (
                settings.paradigm_model if HAS_SETTINGS and settings else "alfred-ft5"
            )
        if timeout is None:
            timeout = settings.paradigm_timeout if HAS_SETTINGS and settings else 300

        # Use retry wrapper if available
        if HAS_RETRY and max_retries > 0:
            return await call_with_retry(
                lambda: self._agent_query_impl(
                    query=query,
                    file_ids=file_ids,
                    force_tool=force_tool,
                    workspace_ids=workspace_ids,
                    private_scope=private_scope,
                    company_scope=company_scope,
                    model=model,
                    chat_setting_id=chat_setting_id,
                    timeout=timeout,
                    response_format=response_format,
                ),
                max_retries=max_retries,
                operation_name="Paradigm agent_query",
            )
        else:
            return await self._agent_query_impl(
                query=query,
                file_ids=file_ids,
                force_tool=force_tool,
                workspace_ids=workspace_ids,
                private_scope=private_scope,
                company_scope=company_scope,
                model=model,
                chat_setting_id=chat_setting_id,
                timeout=timeout,
                response_format=response_format,
            )

    async def _agent_query_impl(
        self,
        query: str,
        file_ids: Optional[List[int]] = None,
        force_tool: Optional[str] = None,
        workspace_ids: Optional[List[int]] = None,
        private_scope: bool = True,
        company_scope: bool = False,
        model: str = "alfred-ft5",
        chat_setting_id: Optional[int] = None,
        timeout: int = 300,
        response_format: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Internal implementation of agent_query without retry wrapper.

        This method contains the actual API call logic and is wrapped by
        agent_query with retry support.
        """
        endpoint = "{}{}".format(self.v3_base_url, self.v3_agent_endpoint)

        # Prefer agent_id over chat_setting_id (deprecated)
        setting_id = chat_setting_id or self.chat_setting_id

        # The Paradigm v3 /threads/turns payload contract is narrower than v2:
        # `ml_model` was rejected with HTTP 500 ("An unexpected error
        # occurred") on every call before this fix, and `private_scope` /
        # `company_scope` are v2 leftovers that the v3 endpoint doesn't
        # document. v3 derives the model from the agent and scopes via
        # workspace_ids / tag_ids / file_ids — see
        # https://docs.lighton.ai/en/developer-resources/agents-and-threads/threads.
        payload: Dict[str, Any] = {"query": query}

        # Use agent_id if available, otherwise chat_setting_id, otherwise
        # omit both entirely — Paradigm then uses the company's default agent
        # (derived from the API key). Sending a 0 chat_setting_id would 400;
        # see https://docs.lighton.ai/api-reference-v3/threads/create-a-conversation-thread.
        if self.agent_id:
            payload["agent_id"] = self.agent_id
        elif setting_id:
            payload["chat_setting_id"] = setting_id

        # Add optional parameters
        if file_ids:
            payload["file_ids"] = file_ids
        if workspace_ids:
            payload["workspace_ids"] = workspace_ids
        if force_tool:
            payload["force_tool"] = force_tool
        if response_format:
            payload["response_format"] = response_format

        logger.info("PARADIGM v3 AGENT QUERY")
        logger.info("ENDPOINT: {}".format(endpoint))
        logger.info("QUERY: {}...".format(query[:100]))
        logger.info("FILE_IDS: {}".format(file_ids))
        logger.info("FORCE_TOOL: {}".format(force_tool or "None (agent chooses)"))
        logger.info("CHAT_SETTING_ID: {}".format(setting_id))

        session = await self._get_session()
        async with session.post(
            endpoint,
            json=payload,
            headers=self._get_headers(),
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as response:
            response_text = await response.text()
            logger.info(
                "RAW RESPONSE: Status {}, Body: {}...".format(
                    response.status, response_text[:500]
                )
            )

            if response.status == 200:
                result = json.loads(response_text)
                answer = _extract_v3_answer(result)
                logger.info("AGENT QUERY SUCCESS")
                logger.info(
                    "ANSWER: {}...".format(answer[:300]) if answer else "No text answer"
                )
                return result

            elif response.status == 202:
                # Background processing - return partial result
                logger.info("AGENT QUERY ACCEPTED (202) - processing in background")
                result = json.loads(response_text)
                return result

            elif response.status in (429, 500, 502, 503, 504):
                # Retryable server errors - raise to trigger retry
                logger.warning(
                    "PARADIGM v3 AGENT RETRYABLE ERROR: {} - {}".format(
                        response.status, response_text
                    )
                )
                raise aiohttp.ClientResponseError(
                    request_info=response.request_info,
                    history=response.history,
                    status=response.status,
                    message=response_text,
                )

            else:
                logger.error(
                    "PARADIGM v3 AGENT ERROR: {} - {}".format(
                        response.status, response_text
                    )
                )
                raise Exception(
                    "Paradigm v3 agent query failed: {} - {}".format(
                        response.status, response_text
                    )
                )

    def extract_answer(self, response: Dict[str, Any]) -> str:
        """Extract text answer from v3 response."""
        return _extract_v3_answer(response)

    # =========================================================================
    # v3 CHAT COMPLETION (Structured Output)
    # =========================================================================

    async def chat_completion(
        self,
        prompt: str,
        model: Optional[str] = None,
        system_prompt: Optional[str] = None,
        guided_choice: Optional[List[str]] = None,
        guided_json: Optional[Dict[str, Any]] = None,
        guided_regex: Optional[str] = None,
    ) -> str:
        """
        Chat completion with optional structured output constraints.

        No documents involved — just a conversation with the AI. Use this for
        parsing, classification, or structured extraction from already-extracted text.

        Args:
            prompt: Your question or instruction
            model: Which AI model to use (default: alfred-ft5)
            system_prompt: Optional instructions for the AI's behavior and output format
            guided_choice: Optional list of allowed response values (forces AI to choose from list)
            guided_json: Optional JSON schema to enforce structured JSON output format
            guided_regex: Optional regex pattern to enforce structured output format

        Returns:
            str: The AI's response (guaranteed to match the guided format if provided)

        Example with guided_json:
            data = await paradigm_client.chat_completion(
                prompt="Extract fields from: " + text,
                guided_json={
                    "type": "object",
                    "properties": {
                        "company_name": {"type": "string"},
                        "siret": {"type": "string"},
                        "address": {"type": "string"}
                    },
                    "required": ["company_name", "siret", "address"]
                }
            )
            # Returns valid JSON string matching the schema

        Example with guided_choice:
            status = await paradigm_client.chat_completion(
                prompt="Classify this result: " + text,
                guided_choice=["validé", "à vérifier", "non validé"]
            )
            # Returns exactly one of the choices
        """
        if model is None:
            model = (
                settings.paradigm_model if HAS_SETTINGS and settings else "alfred-ft5"
            )

        # v3 chat/completions — v2 was deprecated in the Xenial Xerus release
        # (March 2026). v3 keeps the OpenAI-style request/response shape and the
        # guided_json / guided_choice / guided_regex constraints this method
        # relies on, so the migration is transparent to callers. Mirrors the
        # standalone client, which already targets v3.
        endpoint = "{}/api/v3/chat/completions".format(self.v3_base_url)

        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        payload = {"model": model, "messages": messages}

        # Add guided parameters if provided
        if guided_choice:
            payload["guided_choice"] = guided_choice
        if guided_json:
            payload["guided_json"] = guided_json
        if guided_regex:
            payload["guided_regex"] = guided_regex

        logger.info("PARADIGM CHAT COMPLETION")
        logger.info("PROMPT: {}...".format(prompt[:100]))
        if guided_json:
            logger.info("GUIDED_JSON: {}".format(json.dumps(guided_json)[:200]))
        if guided_choice:
            logger.info("GUIDED_CHOICE: {}".format(guided_choice))

        session = await self._get_session()
        async with session.post(
            endpoint,
            json=payload,
            headers=self._get_headers(),
            timeout=aiohttp.ClientTimeout(total=120),
        ) as response:
            response_text = await response.text()

            if response.status == 200:
                result = json.loads(response_text)
                # Extract the completion text from the response
                choices = result.get("choices", [])
                if choices:
                    answer = choices[0].get("message", {}).get("content", "")
                else:
                    answer = ""
                logger.info("CHAT COMPLETION SUCCESS: {}...".format(answer[:200]))
                return answer
            else:
                logger.error(
                    "PARADIGM CHAT COMPLETION ERROR: {} - {}".format(
                        response.status, response_text
                    )
                )
                raise Exception(
                    "Paradigm chat completion failed: {} - {}".format(
                        response.status, response_text
                    )
                )

    # =========================================================================
    # v3 FILE OPERATIONS
    # =========================================================================

    async def get_personal_workspace_id(self) -> int:
        """Return the ID of the caller's personal workspace.

        Calls ``GET /api/v3/workspaces``, filters for ``workspace_type ==
        "personal"``, and caches the result for the lifetime of this client.
        Raises ``Exception`` if no personal workspace is found.

        ``workspace_type`` comes from the enum ``{personal, company, custom}``.
        The personal workspace is the one a user can always write to, so it is
        the safe default upload target — uploading to the *company* workspace
        (the old v2 default) 403s for users without company-workspace rights.
        """
        if self._personal_workspace_id is not None:
            return self._personal_workspace_id

        endpoint = f"{self.v3_base_url}/api/v3/workspaces"
        session = await self._get_session()
        async with session.get(endpoint, headers=self._get_headers()) as response:
            if response.status != 200:
                error_text = await response.text()
                raise Exception(
                    f"Failed to list workspaces ({response.status}): {error_text}"
                )
            data = await response.json()

        for ws in data.get("results", []):
            if ws.get("workspace_type") == "personal":
                wid = int(ws["id"])
                self._personal_workspace_id = wid
                logger.info(f"🗂️ Auto-discovered personal workspace id={wid}")
                return wid

        raise Exception(
            "No personal workspace (workspace_type='personal') found for this API "
            "key. Set LIGHTON_WORKSPACE_ID to pin an explicit workspace."
        )

    async def _resolve_workspace_id(self, workspace_id: Optional[int]) -> int:
        """Resolve the effective upload workspace.

        Order: explicit arg → client default (``self.workspace_id``) →
        auto-discovered personal workspace.
        """
        wid = workspace_id or self.workspace_id
        if wid is None:
            wid = await self.get_personal_workspace_id()
        return wid

    async def upload_file(
        self,
        file_content: bytes,
        filename: str,
        wait_for_embedding: bool = False,
        max_wait_time: int = 300,
        poll_interval: int = 3,
        workspace_id: Optional[int] = None,
        collection_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Upload a file to Paradigm using the POST /api/v3/files endpoint.

        v3 requires an explicit ``workspace_id``. When none is supplied we
        auto-discover the caller's personal workspace (see
        ``_resolve_workspace_id``) — this is what fixes the 403 the old v2
        path hit by defaulting uploads to the company workspace.

        Args:
            file_content: Raw bytes of the file
            filename: Name of the file
            wait_for_embedding: Whether to wait for file to be fully embedded
            max_wait_time: Maximum seconds to wait for embedding (default: 300)
            poll_interval: Seconds between status checks (default: 3)
            workspace_id: Explicit target workspace; auto-resolved when omitted
            collection_type: Accepted for backward compatibility with the v2
                contract (``private``/``company``); v3 targets workspaces by id,
                so this value is ignored in favour of ``workspace_id`` resolution.

        Returns:
            Dict containing file metadata (id, filename, status, etc.)
        """
        wid = await self._resolve_workspace_id(workspace_id)

        endpoint = f"{self.v3_base_url}/api/v3/files"

        # Prepare multipart form data. v3 keys the upload to a workspace_id
        # rather than the v2 purpose/collection_type fields.
        data = aiohttp.FormData()
        data.add_field(
            "file",
            file_content,
            filename=filename,
            content_type="application/octet-stream",
        )
        data.add_field("workspace_id", str(wid))

        headers = {"Authorization": f"Bearer {self.api_key}"}

        try:
            logger.info("📁 PARADIGM FILE UPLOAD (POST /api/v3/files)")
            logger.info(f"📄 FILENAME: {filename}")
            logger.info(f"📦 FILE SIZE: {len(file_content)} bytes")
            logger.info(f"🗂️ WORKSPACE: {wid}")

            session = await self._get_session()
            async with session.post(endpoint, data=data, headers=headers) as response:
                response_text = await response.text()
                logger.info(
                    f"📥 Upload response: {response.status} - {response_text[:500]}"
                )

                if response.status in [200, 201]:
                    result = json.loads(response_text) if response_text else {}

                    file_id = result.get("id")
                    logger.info(
                        f"✅ FILE UPLOADED: ID = {file_id}, filename = {result.get('filename')}"
                    )

                    # Optionally wait for embedding to complete
                    if wait_for_embedding and file_id:
                        logger.info(f"⏳ Waiting for file {file_id} to be embedded...")
                        await self.wait_for_embedding(
                            file_id,
                            max_wait_time=max_wait_time,
                            poll_interval=poll_interval,
                        )
                        result["status"] = "embedded"

                    return result
                else:
                    logger.error(
                        f"❌ UPLOAD ERROR: {response.status} - {response_text}"
                    )
                    raise Exception(
                        f"File upload failed: {response.status} - {response_text}"
                    )

        except aiohttp.ClientError as e:
            logger.error(f"❌ NETWORK ERROR: {str(e)}")
            raise Exception(f"Network error uploading file: {str(e)}")
        except Exception as e:
            logger.error(f"❌ UPLOAD FAILED: {str(e)}")
            raise Exception(f"Paradigm file upload failed: {str(e)}")

    async def get_file(
        self, file_id: int, include_content: bool = False
    ) -> Dict[str, Any]:
        """
        Retrieve file metadata and status from Paradigm.

        Endpoint: GET /api/v3/files/{id}

        Args:
            file_id: The ID of the file to retrieve
            include_content: Include the file content in the response (default: False)

        Returns:
            Dict containing file metadata including status field
        """
        endpoint = f"{self.v3_base_url}/api/v3/files/{file_id}"

        params = {}
        if include_content:
            params["include_content"] = "true"

        try:
            logger.info(f"📄 Getting file info for ID {file_id}")

            session = await self._get_session()
            async with session.get(
                endpoint, params=params, headers=self._get_headers()
            ) as response:
                if response.status == 200:
                    result = await response.json()
                    status = result.get("status", "unknown")
                    filename = result.get("filename", "N/A")
                    logger.info(f"✅ File {file_id} ({filename}): status={status}")
                    return result

                elif response.status == 404:
                    error_text = await response.text()
                    logger.error(f"❌ File {file_id} not found")
                    raise Exception(f"File {file_id} not found: {error_text}")

                else:
                    error_text = await response.text()
                    logger.error(
                        f"❌ Get file failed: {response.status} - {error_text}"
                    )
                    raise Exception(
                        f"Get file API error {response.status}: {error_text}"
                    )

        except Exception as e:
            logger.error(f"❌ Get file error: {str(e)}")
            raise

    async def get_file_chunks(self, file_id: int) -> Dict[str, Any]:
        """
        Retrieve all chunks for a given document file.

        Endpoint: GET /api/v2/files/{id}/chunks

        Args:
            file_id: The ID of the file to retrieve chunks from

        Returns:
            Dict containing document chunks and metadata
        """
        endpoint = f"{self.base_url}/api/v2/files/{file_id}/chunks"

        try:
            logger.info(f"📄 Getting chunks for file {file_id}")

            session = await self._get_session()
            async with session.get(endpoint, headers=self._get_headers()) as response:
                if response.status == 200:
                    result = await response.json()
                    num_chunks = len(result.get("chunks", []))
                    logger.info(f"✅ Retrieved {num_chunks} chunks from file {file_id}")
                    return result

                elif response.status == 404:
                    error_text = await response.text()
                    logger.error(f"❌ File {file_id} not found")
                    raise Exception(f"File {file_id} not found: {error_text}")

                else:
                    error_text = await response.text()
                    logger.error(
                        f"❌ Get file chunks failed: {response.status} - {error_text}"
                    )
                    raise Exception(
                        f"Get file chunks API error {response.status}: {error_text}"
                    )

        except Exception as e:
            logger.error(f"❌ Get file chunks error: {str(e)}")
            raise

    async def delete_file(self, file_id: int) -> bool:
        """
        Delete a file from Paradigm.

        Endpoint: DELETE /api/v3/files/{id}

        Args:
            file_id: The ID of the file to delete

        Returns:
            bool: True if deleted successfully, False if not found
        """
        endpoint = f"{self.v3_base_url}/api/v3/files/{file_id}"

        try:
            logger.info(f"🗑️ Deleting file: {file_id}")

            session = await self._get_session()
            async with session.delete(
                endpoint, headers=self._get_headers()
            ) as response:
                if response.status in [200, 204]:
                    logger.info(f"✅ File deleted: ID={file_id}")
                    return True
                elif response.status == 404:
                    logger.warning(f"File not found for deletion: {file_id}")
                    return False
                else:
                    error_text = await response.text()
                    raise Exception(
                        f"Paradigm delete file API error {response.status}: {error_text}"
                    )

        except aiohttp.ClientError as e:
            raise Exception(f"Network error calling Paradigm delete file API: {str(e)}")
        except Exception as e:
            raise Exception(f"Paradigm delete file failed: {str(e)}")

    async def wait_for_embedding(
        self,
        file_id: int,
        max_wait_time: int = 300,
        poll_interval: int = 2,
        initial_delay: int = 3,
    ) -> Dict[str, Any]:
        """
        Wait for a file to be fully embedded and ready for use.

        Includes retry logic for initial "file not found" errors.

        Args:
            file_id: The ID of the file to wait for
            max_wait_time: Maximum time to wait in seconds (default: 300)
            poll_interval: Time between status checks in seconds (default: 2)
            initial_delay: Initial delay before first check (default: 3)

        Returns:
            Dict: Final file info when status is 'embedded'
        """
        try:
            logger.info(
                f"⏳ Waiting for file {file_id} to be embedded (max={max_wait_time}s, interval={poll_interval}s)"
            )

            # Initial delay to allow file to be registered
            logger.info(
                f"⏳ Initial delay of {initial_delay}s to allow file registration..."
            )
            await asyncio.sleep(initial_delay)

            elapsed = initial_delay
            not_found_retries = 0
            max_not_found_retries = 10

            while elapsed < max_wait_time:
                try:
                    file_info = await self.get_file(file_id)
                    status = file_info.get("status", "").lower()
                    filename = file_info.get("filename", "N/A")

                    logger.info(
                        f"🔄 File {file_id} ({filename}): status={status} (elapsed: {elapsed}s)"
                    )

                    # Reset not_found counter on successful fetch
                    not_found_retries = 0

                    if status == "embedded":
                        logger.info(f"✅ File {file_id} is embedded and ready!")
                        return file_info

                    # v3 reports terminal failures as fail / parsing_failed /
                    # embedding_failed (v2 used the bare "failed"). Treat all of
                    # them as fatal so we fail fast instead of polling to timeout.
                    elif status in (
                        "failed",
                        "fail",
                        "parsing_failed",
                        "embedding_failed",
                    ):
                        detail = file_info.get("status_detail") or status
                        logger.error(f"❌ File {file_id} processing failed: {detail}")
                        raise Exception(f"File {file_id} processing failed: {detail}")

                except Exception as e:
                    error_str = str(e).lower()
                    # Handle "file not found" errors during initial period
                    if "not found" in error_str or "no document matches" in error_str:
                        not_found_retries += 1
                        if not_found_retries <= max_not_found_retries:
                            logger.warning(
                                f"⚠️ File {file_id} not yet available (retry {not_found_retries}/{max_not_found_retries}), waiting..."
                            )
                        else:
                            logger.error(
                                f"❌ File {file_id} not found after {max_not_found_retries} retries"
                            )
                            raise
                    else:
                        raise

                await asyncio.sleep(poll_interval)
                elapsed += poll_interval

            logger.error(
                f"⏰ Timeout waiting for file {file_id} after {max_wait_time}s"
            )
            raise Exception(f"Timeout waiting for file {file_id} to be embedded")

        except Exception as e:
            logger.error(f"❌ Wait for embedding error: {str(e)}")
            raise

    # =========================================================================
    # TOOL & AGENT DISCOVERY METHODS
    # =========================================================================

    async def list_agents(self) -> List[Dict[str, Any]]:
        """
        List available agents for the current API key.

        Calls GET /api/v3/agents to discover which agents the user has access to,
        including their tools, workspaces, and configuration.

        Returns:
            list: List of agent dicts with id, name, description, tools, etc.
        """
        endpoint = "{}/api/v3/agents".format(self.v3_base_url)
        logger.info("Discovering agents from: {}".format(endpoint))

        try:
            session = await self._get_session()
            async with session.get(
                endpoint,
                headers=self._get_headers(),
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                if response.status == 200:
                    result = await response.json()
                    agents = result.get("results", [])
                    logger.info("Discovered {} agents".format(len(agents)))
                    return agents
                else:
                    error_text = await response.text()
                    logger.error(
                        "Agent discovery failed: {} - {}".format(
                            response.status, error_text
                        )
                    )
                    raise Exception(
                        "Agent discovery failed: {} - {}".format(
                            response.status, error_text
                        )
                    )
        except Exception as e:
            logger.error("Agent discovery error: {}".format(str(e)))
            raise

    async def get_agent_tools(self, agent_id: int) -> Dict[str, Any]:
        """
        Get the tools (native + MCP servers) available to a specific agent.

        Calls GET /api/v3/agents/{id}/tools to discover what tools the agent can use.

        Args:
            agent_id: The Paradigm agent ID

        Returns:
            dict: {"native": [...], "mcp_servers": [...]}
        """
        endpoint = "{}/api/v3/agents/{}/tools".format(self.v3_base_url, agent_id)
        logger.info("Discovering tools for agent {}: {}".format(agent_id, endpoint))

        try:
            session = await self._get_session()
            async with session.get(
                endpoint,
                headers=self._get_headers(),
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                if response.status == 200:
                    result = await response.json()
                    native_count = len(result.get("native", []))
                    mcp_count = len(result.get("mcp_servers", []))
                    logger.info(
                        "Agent {} has {} native tools and {} MCP servers".format(
                            agent_id, native_count, mcp_count
                        )
                    )
                    return result
                else:
                    error_text = await response.text()
                    logger.error(
                        "Agent tools discovery failed: {} - {}".format(
                            response.status, error_text
                        )
                    )
                    raise Exception(
                        "Agent tools discovery failed: {} - {}".format(
                            response.status, error_text
                        )
                    )
        except Exception as e:
            logger.error("Agent tools discovery error: {}".format(str(e)))
            raise

    async def discover_all(self) -> Dict[str, Any]:
        """
        Discover all agents and their tools for the current API key.

        Combines list_agents() and get_agent_tools() to return a complete picture
        of what's available.

        Returns:
            dict: {"agents": [...], "tools_by_agent": {agent_id: {native: [...], mcp_servers: [...]}}}
        """
        agents = await self.list_agents()
        tools_by_agent = {}

        for agent in agents:
            agent_id = agent.get("id")
            if agent_id:
                try:
                    tools = await self.get_agent_tools(agent_id)
                    tools_by_agent[agent_id] = tools
                except Exception as e:
                    logger.warning(
                        "Failed to get tools for agent {}: {}".format(agent_id, str(e))
                    )
                    tools_by_agent[agent_id] = {"native": [], "mcp_servers": []}

        return {"agents": agents, "tools_by_agent": tools_by_agent}


# Global instance used by main.py and other modules
paradigm_client = ParadigmClient() if HAS_SETTINGS else None


# Module exports
__all__ = [
    "ParadigmClient",
    "paradigm_client",
    "_extract_v3_answer",
]
