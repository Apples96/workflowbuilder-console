"""
Standalone Paradigm API Client (v3)
=====================================

Self-contained Paradigm API client vendored into generated workflow packages.
Zero dependencies beyond aiohttp and the standard library.

All operations use the v3 API. File uploads target the caller's personal
workspace by default; set ``workspace_id`` on the constructor (or pass it
per-call) to override. If neither is supplied, the client auto-discovers
the personal workspace via ``GET /api/v3/workspaces`` on first upload.

Version: 3.0.0 (full v3 migration)
"""

import aiohttp
import asyncio
import json
import logging
from typing import Optional, List, Dict, Any

logger = logging.getLogger(__name__)


# ============================================================================
# JSON CLEANING UTILITIES
# ============================================================================


def clean_json_response(text: str) -> str:
    """Strip markdown code fences from an LLM JSON response."""
    if not text:
        return text
    text = text.strip()
    if text.startswith("```json"):
        text = text[7:]
    elif text.startswith("```"):
        text = text[3:]
    if text.endswith("```"):
        text = text[:-3]
    return text.strip()


def _extract_v3_answer(response: Dict[str, Any]) -> str:
    """Extract the text answer from a v3 AnswerResponse.

    Tries the top-level ``answer`` field first (v3 native), then falls back
    to parsing ``messages[].parts[].type=="text"`` for older response shapes.
    """
    # v3 native: top-level answer string
    if isinstance(response.get("answer"), str):
        return response["answer"]

    # Fallback: parse messages/parts structure
    messages = response.get("messages", [])
    if messages:
        last_message = messages[-1]
        for part in reversed(last_message.get("parts", [])):
            if part.get("type") == "text":
                return part.get("text", "")
    return ""


class ParadigmClient:
    """Standalone client for the LightOn Paradigm API (v3).

    All file operations target ``/api/v3/files``. Agent queries use
    ``/api/v3/threads/turns``. The client reuses a single aiohttp session
    across requests for performance.

    Workspace resolution for file uploads:
      1. ``workspace_id`` kwarg passed to ``upload_file()``
      2. ``self.workspace_id`` set on the constructor
      3. Auto-discovered personal workspace (``workspace_type == "personal"``)
         via ``GET /api/v3/workspaces``, cached for the client lifetime.
    """

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://paradigm.lighton.ai",
        workspace_id: Optional[int] = None,
        agent_id: Optional[int] = None,
        # Legacy param kept for backward compat with existing combined.py exports.
        chat_setting_id: Optional[int] = None,
        v3_base_url: Optional[str] = None,
    ):
        self.api_key = api_key
        self.base_url = (v3_base_url or base_url).rstrip("/")
        self.workspace_id = workspace_id
        self.agent_id = agent_id
        self.headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }
        self._session: Optional[aiohttp.ClientSession] = None
        self._personal_workspace_id: Optional[int] = None
        logger.info("ParadigmClient initialised: %s", self.base_url)

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def close(self):
        """Close the shared HTTP session. Call in a finally block."""
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    # =========================================================================
    # WORKSPACE DISCOVERY
    # =========================================================================

    async def get_personal_workspace_id(self) -> int:
        """Return the ID of the caller's personal workspace.

        Calls ``GET /api/v3/workspaces``, filters for ``workspace_type ==
        "personal"``, and caches the result for the lifetime of this client.
        Raises ``RuntimeError`` if no personal workspace is found.

        Note: the API returns ``workspace_type`` values from the enum
        ``{personal, company, custom}``. An earlier version of this code
        filtered on ``"private"`` (the membership-group name, a distinct
        concept from workspace type) and never matched any real workspace.
        """
        if self._personal_workspace_id is not None:
            return self._personal_workspace_id

        endpoint = f"{self.base_url}/api/v3/workspaces"
        session = await self._get_session()
        async with session.get(endpoint, headers=self.headers) as response:
            if response.status != 200:
                error_text = await response.text()
                raise RuntimeError(
                    f"Failed to list workspaces ({response.status}): {error_text}"
                )
            data = await response.json()

        workspaces = data.get("results", [])
        for ws in workspaces:
            if ws.get("workspace_type") == "personal":
                wid = int(ws["id"])
                self._personal_workspace_id = wid
                logger.info("Auto-discovered personal workspace id=%s", wid)
                return wid

        raise RuntimeError(
            "No personal workspace (workspace_type='personal') found for this API key. "
            "Set PARADIGM_WORKSPACE_ID explicitly in your environment."
        )

    # =========================================================================
    # v3 AGENT API  (primary query interface)
    # =========================================================================

    async def agent_query(
        self,
        query: str,
        file_ids: Optional[List[int]] = None,
        force_tool: Optional[str] = None,
        workspace_ids: Optional[List[int]] = None,
        model: Optional[str] = None,
        agent_id: Optional[int] = None,
        timeout: int = 300,
        response_format: Optional[Dict[str, Any]] = None,
        # Legacy params accepted for compat with older combined.py exports
        chat_setting_id: Optional[int] = None,
        private_scope: bool = True,
        company_scope: bool = False,
    ) -> Dict[str, Any]:
        """Send a query to the default (or specified) agent via POST /api/v3/threads/turns.

        Returns the full AnswerResponse dict. Use ``extract_answer()`` to get
        the text result.

        Args:
            query: Natural-language question or instruction.
            file_ids: File IDs to include as context.
            force_tool: ``"document_search"``, ``"document_analysis"``, etc.
            workspace_ids: Restrict search to specific workspace IDs.
            model: Optional override; v3 normally derives the model from the
                agent. Only included in the payload when explicitly set —
                sending an unrecognized value triggers HTTP 500 on the v3
                endpoint.
            agent_id: Override the agent; omit to use the company default.
            timeout: Request timeout in seconds.
            response_format: JSON schema for structured output.
        """
        endpoint = f"{self.base_url}/api/v3/threads/turns"
        effective_agent_id = agent_id or self.agent_id

        # The v3 /threads/turns endpoint determines the model from the chosen
        # agent. Sending ``ml_model`` was the v2 contract; carrying it over
        # makes the v3 endpoint return HTTP 500 ("An unexpected error occurred"
        # on every attempt). Only include it if a caller explicitly opts in.
        payload: Dict[str, Any] = {"query": query}
        if model:
            payload["ml_model"] = model
        if effective_agent_id:
            payload["agent_id"] = effective_agent_id
        if file_ids:
            payload["file_ids"] = file_ids
        if workspace_ids:
            payload["workspace_ids"] = workspace_ids
        if force_tool:
            payload["force_tool"] = force_tool
        if response_format:
            payload["response_format"] = response_format

        logger.info("agent_query force_tool=%s file_ids=%s", force_tool, file_ids)
        try:
            session = await self._get_session()
            async with session.post(
                endpoint,
                json=payload,
                headers=self.headers,
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as response:
                response_text = await response.text()
                if response.status in (200, 202):
                    result = json.loads(response_text)
                    logger.info(
                        "agent_query status=%s answer=%s...",
                        response.status,
                        _extract_v3_answer(result)[:80],
                    )
                    return result
                logger.error(
                    "agent_query failed %s: %s", response.status, response_text[:300]
                )
                raise Exception(
                    f"Paradigm v3 agent query failed: {response.status} - {response_text}"
                )
        except asyncio.TimeoutError:
            raise Exception(f"Agent query timed out after {timeout}s")
        except aiohttp.ClientError as e:
            raise Exception(f"Network error calling Paradigm v3 agent API: {e}")

    def extract_answer(self, response: Dict[str, Any]) -> str:
        """Extract the text answer from an agent_query response."""
        return _extract_v3_answer(response)

    # =========================================================================
    # v3 FILE OPERATIONS
    # =========================================================================

    async def upload_file(
        self,
        file_content: bytes,
        filename: str,
        workspace_id: Optional[int] = None,
        collection_type: Optional[str] = None,  # ignored in v3; kept for compat
    ) -> Dict[str, Any]:
        """Upload a file to Paradigm via POST /api/v3/files.

        ``workspace_id`` resolution order:
          1. The ``workspace_id`` argument to this call.
          2. ``self.workspace_id`` set on the constructor.
          3. Auto-discovered personal workspace (cached after first call).
        """
        wid = workspace_id or self.workspace_id
        if wid is None:
            wid = await self.get_personal_workspace_id()

        endpoint = f"{self.base_url}/api/v3/files"
        data = aiohttp.FormData()
        data.add_field("file", file_content, filename=filename)
        data.add_field("workspace_id", str(wid))

        headers = {"Authorization": f"Bearer {self.api_key}"}
        logger.info(
            "upload_file %s (%d bytes) workspace=%s", filename, len(file_content), wid
        )
        try:
            session = await self._get_session()
            async with session.post(endpoint, data=data, headers=headers) as response:
                if response.status in (200, 201):
                    result = await response.json()
                    logger.info("upload_file ok id=%s", result.get("id"))
                    return result
                error_text = await response.text()
                raise Exception(f"File upload failed: {response.status} - {error_text}")
        except Exception as e:
            logger.error("upload_file error: %s", e)
            raise

    async def get_file(
        self,
        file_id: int,
        include_content: bool = False,
    ) -> Dict[str, Any]:
        """Retrieve file metadata via GET /api/v3/files/{id}."""
        endpoint = f"{self.base_url}/api/v3/files/{file_id}"
        params = {"include_content": "true"} if include_content else {}
        try:
            session = await self._get_session()
            async with session.get(
                endpoint, params=params, headers=self.headers
            ) as response:
                if response.status == 200:
                    result = await response.json()
                    logger.info("get_file %s status=%s", file_id, result.get("status"))
                    return result
                if response.status == 404:
                    error_text = await response.text()
                    raise Exception(f"File {file_id} not found: {error_text}")
                error_text = await response.text()
                raise Exception(f"Get file failed: {response.status} - {error_text}")
        except Exception as e:
            logger.error("get_file error: %s", e)
            raise

    async def delete_file(self, file_id: int) -> Dict[str, Any]:
        """Delete a file via DELETE /api/v3/files/{id}."""
        endpoint = f"{self.base_url}/api/v3/files/{file_id}"
        try:
            session = await self._get_session()
            async with session.delete(endpoint, headers=self.headers) as response:
                if response.status in (200, 204):
                    logger.info("delete_file %s ok", file_id)
                    return {"success": True, "file_id": file_id}
                error_text = await response.text()
                raise Exception(f"Delete file failed: {response.status} - {error_text}")
        except Exception as e:
            logger.error("delete_file error: %s", e)
            raise

    async def wait_for_embedding(
        self,
        file_id: int,
        max_wait_time: int = 300,
        poll_interval: int = 2,
    ) -> Dict[str, Any]:
        """Poll GET /api/v3/files/{id} until status is ``embedded``."""
        elapsed = 0
        while elapsed < max_wait_time:
            file_info = await self.get_file(file_id)
            status = file_info.get("status", "").lower()
            logger.info(
                "wait_for_embedding file=%s status=%s elapsed=%ds",
                file_id,
                status,
                elapsed,
            )
            if status == "embedded":
                return file_info
            if status == "failed":
                raise Exception(
                    f"File {file_id} embedding failed: {file_info.get('status_detail')}"
                )
            await asyncio.sleep(poll_interval)
            elapsed += poll_interval
        raise Exception(
            f"Timeout waiting for file {file_id} to embed after {max_wait_time}s"
        )

    # =========================================================================
    # v3 RETRIEVAL  (replaces v2 document_search / query)
    # =========================================================================

    async def retrieve_chunks(
        self,
        query: str,
        file_ids: Optional[List[int]] = None,
        workspace_ids: Optional[List[int]] = None,
        tag_ids: Optional[List[int]] = None,
        skip_rerank: bool = False,
        mode: str = "text",
        top_k: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Invoke the v3 retrieval pipeline via POST /api/v3/retrieve.

        Returns matched document chunks with optional reranker scores.
        Use ``file_ids`` to restrict to specific files, or ``workspace_ids``
        to restrict to specific workspaces (cannot combine with ``file_ids``).
        """
        endpoint = f"{self.base_url}/api/v3/retrieve"
        payload: Dict[str, Any] = {
            "query": query,
            "mode": mode,
            "skip_rerank": skip_rerank,
        }
        if file_ids:
            payload["file_id"] = file_ids
        if workspace_ids:
            payload["workspace_id"] = workspace_ids
        if tag_ids:
            payload["tag_id"] = tag_ids
        if top_k is not None:
            payload["top_k"] = top_k

        try:
            session = await self._get_session()
            async with session.post(
                endpoint, json=payload, headers=self.headers
            ) as response:
                if response.status == 200:
                    result = await response.json()
                    logger.info(
                        "retrieve_chunks returned %d chunks",
                        len(result.get("chunks", [])),
                    )
                    return result
                error_text = await response.text()
                raise Exception(
                    f"Retrieve chunks failed: {response.status} - {error_text}"
                )
        except Exception as e:
            logger.error("retrieve_chunks error: %s", e)
            raise

    async def document_search(
        self,
        query: str,
        file_ids: Optional[List[int]] = None,
        workspace_ids: Optional[List[int]] = None,
        force_tool: str = "document_search",
        **kwargs,
    ) -> Dict[str, Any]:
        """Search documents via agent_query (force_tool=document_search).

        Wraps ``agent_query``; use ``extract_answer()`` to get the text.
        Keyword arguments from the v2 signature are accepted but ignored.
        """
        return await self.agent_query(
            query=query,
            file_ids=file_ids,
            workspace_ids=workspace_ids,
            force_tool=force_tool,
        )

    async def search_with_vision_fallback(
        self,
        query: str,
        file_ids: Optional[List[int]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Try document_search; retry if the result looks weak."""
        result = await self.agent_query(
            query=query, file_ids=file_ids, force_tool="document_search"
        )
        answer = _extract_v3_answer(result).strip()
        failure_indicators = [
            "not found",
            "no information",
            "cannot find",
            "unable to",
            "n/a",
        ]
        if answer and not any(ind in answer.lower() for ind in failure_indicators):
            return result
        logger.info("search result weak; retrying")
        return await self.agent_query(
            query=query, file_ids=file_ids, force_tool="document_search"
        )

    # =========================================================================
    # v3 CHAT COMPLETIONS
    # =========================================================================

    async def chat_completion(
        self,
        prompt: str,
        model: str = "alfred-ft5",
        system_prompt: Optional[str] = None,
        guided_choice: Optional[List[str]] = None,
        guided_json: Optional[Dict[str, Any]] = None,
        guided_regex: Optional[str] = None,
    ) -> str:
        """Call POST /api/v3/chat/completions and return the response text."""
        endpoint = f"{self.base_url}/api/v3/chat/completions"
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        payload: Dict[str, Any] = {"model": model, "messages": messages}
        if guided_choice:
            payload["guided_choice"] = guided_choice
        if guided_json:
            payload["guided_json"] = guided_json
        if guided_regex:
            payload["guided_regex"] = guided_regex

        try:
            session = await self._get_session()
            async with session.post(
                endpoint, json=payload, headers=self.headers
            ) as response:
                if response.status == 200:
                    result = await response.json()
                    answer = result["choices"][0]["message"]["content"]
                    logger.info("chat_completion ok (%d chars)", len(answer))
                    return answer
                error_text = await response.text()
                raise Exception(
                    f"Chat completion failed: {response.status} - {error_text}"
                )
        except Exception as e:
            logger.error("chat_completion error: %s", e)
            raise

    # =========================================================================
    # DOCUMENT ANALYSIS  (now via agent_query)
    # =========================================================================

    async def analyze_documents_with_polling(
        self,
        query: str,
        document_ids: List[int],
        model: Optional[str] = None,
        private: bool = True,
        max_wait_time: int = 300,
        poll_interval: int = 5,
    ) -> str:
        """Analyse documents via agent_query with force_tool=document_analysis.

        The v3 agent endpoint handles completion synchronously, so polling is
        no longer required. ``max_wait_time`` is used as the request timeout.
        """
        result = await self.agent_query(
            query=query,
            file_ids=document_ids,
            force_tool="document_analysis",
            model=model or "alfred-ft5",
            timeout=max_wait_time,
        )
        return (
            _extract_v3_answer(result)
            or "Document analysis completed (no text answer returned)"
        )

    async def document_analysis_start(
        self,
        query: str,
        document_ids: List[int],
        model: Optional[str] = None,
        private: bool = True,
    ) -> str:
        """Backward-compat shim: runs analysis synchronously and caches result."""
        result = await self.agent_query(
            query=query,
            file_ids=document_ids,
            force_tool="document_analysis",
            model=model or "alfred-ft5",
        )
        answer = _extract_v3_answer(result)
        fake_id = "v3-inline"
        if not hasattr(self, "_cached_analysis"):
            self._cached_analysis = {}
        self._cached_analysis[fake_id] = {"status": "completed", "result": answer}
        return fake_id

    async def document_analysis_get_result(
        self, chat_response_id: str
    ) -> Dict[str, Any]:
        """Backward-compat shim: returns cached result from document_analysis_start."""
        cached = getattr(self, "_cached_analysis", {})
        return cached.get(chat_response_id, {"status": "processing"})

    # =========================================================================
    # LEGACY v2 METHODS  (no v3 equivalent; kept for generated combined.py compat)
    # =========================================================================

    async def filter_chunks(
        self,
        query: str,
        chunk_ids: List[str],
        n: Optional[int] = None,
        model: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Filter chunks by relevance (v2 endpoint; no direct v3 equivalent)."""
        endpoint = f"{self.base_url}/api/v2/filter/chunks"
        payload: Dict[str, Any] = {"query": query, "chunk_ids": chunk_ids}
        if n is not None:
            payload["n"] = n
        if model is not None:
            payload["model"] = model
        try:
            session = await self._get_session()
            async with session.post(
                endpoint, json=payload, headers=self.headers
            ) as response:
                if response.status == 200:
                    result = await response.json()
                    logger.info(
                        "filter_chunks returned %d chunks",
                        len(result.get("chunks", [])),
                    )
                    return result
                error_text = await response.text()
                raise Exception(
                    f"Filter chunks failed: {response.status} - {error_text}"
                )
        except Exception as e:
            logger.error("filter_chunks error: %s", e)
            raise

    async def get_file_chunks(self, file_id: int) -> Dict[str, Any]:
        """Get all chunks for a file (v2 endpoint; no direct v3 equivalent)."""
        endpoint = f"{self.base_url}/api/v2/files/{file_id}/chunks"
        try:
            session = await self._get_session()
            async with session.get(endpoint, headers=self.headers) as response:
                if response.status == 200:
                    result = await response.json()
                    logger.info(
                        "get_file_chunks file=%s chunks=%d",
                        file_id,
                        len(result.get("chunks", [])),
                    )
                    return result
                if response.status == 404:
                    error_text = await response.text()
                    raise Exception(f"File {file_id} not found: {error_text}")
                error_text = await response.text()
                raise Exception(
                    f"Get file chunks failed: {response.status} - {error_text}"
                )
        except Exception as e:
            logger.error("get_file_chunks error: %s", e)
            raise

    async def query(
        self,
        query: str,
        collection: Optional[str] = None,
        n: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Extract raw chunks from the knowledge base (delegates to retrieve_chunks)."""
        return await self.retrieve_chunks(query=query, top_k=n)

    async def analyze_image(
        self,
        query: str,
        document_ids: List[str],
        model: Optional[str] = None,
        private: bool = False,
    ) -> str:
        """Analyse images via agent_query (replaces v2 image-analysis endpoint)."""
        ids = [int(d) for d in document_ids if str(d).isdigit()]
        result = await self.agent_query(
            query=query, file_ids=ids or None, force_tool="document_search"
        )
        return _extract_v3_answer(result)


# Module metadata
__version__ = "3.0.0"
__author__ = "LightOn Workflow Builder Team"
__all__ = ["ParadigmClient", "_extract_v3_answer", "clean_json_response"]
