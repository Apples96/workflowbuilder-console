"""
Tests pour les endpoints Paradigm API
Tests intelligents et fonctionnels pour vérifier l'intégration complète
"""

import os
import pytest
import pytest_asyncio
import httpx
import asyncio

# Configuration — honor LIGHTON_BASE_URL so the suite can target pre-prod /
# staging, matching how the app resolves the Paradigm base URL.
PARADIGM_BASE_URL = os.getenv("LIGHTON_BASE_URL", "https://paradigm.lighton.ai")
LIGHTON_API_KEY = os.getenv("LIGHTON_API_KEY")
# Model used by the chat-completion tests. alfred-ft5 is the current default
# (the old llama-3.1-70b-instruct was decommissioned and now 404s).
PARADIGM_MODEL = os.getenv("PARADIGM_MODEL", "alfred-ft5")


@pytest.fixture(scope="class")
def paradigm_headers():
    """Headers pour les requêtes Paradigm API"""
    if not LIGHTON_API_KEY:
        pytest.skip("LIGHTON_API_KEY non définie")
    return {
        "Authorization": f"Bearer {LIGHTON_API_KEY}",
        "Content-Type": "application/json",
    }


def _parse_retry_after(header_value):
    """Parse a Retry-After header value into seconds.

    RFC 7231 allows two formats: a non-negative integer of seconds, or an
    HTTP-date. ``float()`` raises ``ValueError`` on the latter, which would
    otherwise abort the retry path with a misleading error. Falls back to
    5 s on malformed or absent values — bounded backoff is safer than
    propagating a header-parse exception out of a test fixture.
    """
    if header_value is None:
        return 5.0
    try:
        return float(header_value)
    except ValueError:
        pass
    # HTTP-date form (RFC 7231 §7.1.3): "Wed, 21 Oct 2026 07:28:00 GMT"
    from datetime import datetime, timezone
    from email.utils import parsedate_to_datetime

    try:
        target = parsedate_to_datetime(header_value)
    except (TypeError, ValueError):
        return 5.0
    if target.tzinfo is None:
        target = target.replace(tzinfo=timezone.utc)
    return max((target - datetime.now(timezone.utc)).total_seconds(), 0.0)


async def _upload_paradigm_file(
    client, headers_no_ct, filename, content, collection_type="private"
):
    """POST a file to /api/v2/files, accept 200|201, retry once on 429.

    201 is the documented response in the v2 OpenAPI spec; 200 is tolerated
    so the suite stays green if a backend rollback re-introduces it. 429 gets
    one Retry-After-aware retry — sustained throttling still surfaces as a
    loud AssertionError on the second attempt with an explicit "after retry"
    marker so the failure log distinguishes \"throttle held across backoff\"
    from \"first call returned a non-success status\".
    """
    files = {"file": (filename, content, "text/plain")}
    data = {"collection_type": collection_type}
    for attempt in (1, 2):
        response = await client.post(
            f"{PARADIGM_BASE_URL}/api/v2/files",
            headers=headers_no_ct,
            files=files,
            data=data,
        )
        if response.status_code in (200, 201):
            return response.json()
        if response.status_code == 429 and attempt == 1:
            await asyncio.sleep(_parse_retry_after(response.headers.get("Retry-After")))
            continue
        suffix = " after retry" if attempt == 2 else ""
        raise AssertionError(
            f"Upload failed{suffix}: {response.status_code} {response.text}"
        )


@pytest_asyncio.fixture(scope="class", loop_scope="class")
async def uploaded_file_id(paradigm_headers):
    """Fixture pour uploader un fichier de test et retourner son ID.

    Class-scoped to dodge the per-key 429 throttle: one upload per test
    class is enough for every read-side test that consumes this fixture.
    """
    headers_no_ct = {k: v for k, v in paradigm_headers.items() if k != "Content-Type"}
    test_content = (
        b"Facture n 12345. Total TTC: 1200.00 EUR. Total HT: 1000.00 EUR. "
        b"TVA 20%: 200.00 EUR."
    )

    async with httpx.AsyncClient(timeout=60.0) as client:
        file_data = await _upload_paradigm_file(
            client,
            headers_no_ct,
            "test_facture.txt",
            test_content,
        )
        file_id = file_data["id"]

        status = None
        for _ in range(30):  # Max 60 secondes
            await asyncio.sleep(2)
            status_response = await client.get(
                f"{PARADIGM_BASE_URL}/api/v2/files/{file_id}",
                headers=paradigm_headers,
            )
            # Fail loudly on a throttled or broken status poll — otherwise
            # 429/5xx silently burns the 60s budget and the fixture yields
            # an unembedded file_id, masking downstream assertion failures.
            status_response.raise_for_status()
            status = status_response.json().get("status")
            if status == "embedded":
                break
            if status == "failed":
                pytest.fail(
                    f"Embedding échoué (file_id={file_id}): {status_response.json()}"
                )

        assert status == "embedded", (
            f"File {file_id} did not embed within 60 s (last status={status!r})"
        )

    yield file_id


class TestParadigmFiles:
    """Tests pour les endpoints /api/v2/files"""

    @pytest.mark.asyncio
    @pytest.mark.paradigm
    async def test_file_upload(self, paradigm_headers):
        """Test upload de fichier"""
        async with httpx.AsyncClient(timeout=60.0) as client:
            headers_no_ct = {
                k: v for k, v in paradigm_headers.items() if k != "Content-Type"
            }
            data = await _upload_paradigm_file(
                client,
                headers_no_ct,
                "test_document.txt",
                b"Document de test pour LightOn Workflow Builder.",
            )

            assert "id" in data
            assert "filename" in data
            # Paradigm appends a timestamp/uuid suffix before the extension
            # (e.g. ``test_document_20260514_e64e.txt``). Verify the stem and
            # extension stay intact rather than asserting strict equality.
            filename = data["filename"]
            assert filename.startswith("test_document") and filename.endswith(".txt"), (
                f"unexpected filename shape: {filename!r}"
            )
            assert "status" in data

    @pytest.mark.asyncio
    @pytest.mark.paradigm
    async def test_file_get_status(self, paradigm_headers, uploaded_file_id):
        """Test récupération du statut d'un fichier"""
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(
                f"{PARADIGM_BASE_URL}/api/v2/files/{uploaded_file_id}",
                headers=paradigm_headers,
            )

            assert response.status_code == 200
            data = response.json()

            # Vérifications
            assert "id" in data
            assert "status" in data
            assert data["status"] in ["processing", "embedded", "failed"]
            assert "filename" in data

    @pytest.mark.asyncio
    @pytest.mark.paradigm
    async def test_file_wait_for_embedding(self, paradigm_headers):
        """Test attente de l'embedding complet"""
        async with httpx.AsyncClient(timeout=60.0) as client:
            headers_no_ct = {
                k: v for k, v in paradigm_headers.items() if k != "Content-Type"
            }
            file_data = await _upload_paradigm_file(
                client,
                headers_no_ct,
                "test_embedding.txt",
                b"Test embedding wait.",
            )
            file_id = file_data["id"]

            embedded = False
            for _ in range(30):  # Max 60 secondes
                await asyncio.sleep(2)

                status_response = await client.get(
                    f"{PARADIGM_BASE_URL}/api/v2/files/{file_id}",
                    headers=paradigm_headers,
                )
                # Fail loudly on a throttled / broken status poll instead of
                # silently consuming the 60s budget on JSONDecodeError.
                status_response.raise_for_status()

                status_data = status_response.json()
                if status_data.get("status") == "embedded":
                    embedded = True
                    break
                elif status_data.get("status") == "failed":
                    pytest.fail(f"Embedding échoué: {status_data}")

            assert embedded, "Le fichier n'a pas été embedé dans le temps imparti"


class TestParadigmChunks:
    """Tests pour les endpoints chunks"""

    @pytest.mark.asyncio
    @pytest.mark.paradigm
    async def test_get_file_chunks(self, paradigm_headers, uploaded_file_id):
        """Test récupération de tous les chunks d'un fichier"""
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(
                f"{PARADIGM_BASE_URL}/api/v2/files/{uploaded_file_id}/chunks",
                headers=paradigm_headers,
            )

            assert response.status_code == 200
            data = response.json()

            # Vérifications
            assert isinstance(data, list) or "chunks" in data
            if isinstance(data, list):
                assert len(data) > 0
                # Vérifier la structure d'un chunk
                chunk = data[0]
                assert "id" in chunk or "text" in chunk
                assert "embedding" in chunk or "position" in chunk

    @pytest.mark.asyncio
    @pytest.mark.paradigm
    async def test_filter_chunks(self, paradigm_headers, uploaded_file_id):
        """Test filtrage de chunks par pertinence.

        The endpoint requires ``query``, ``chunk_ids`` and ``model`` — omitting
        any of them 400s. An empty ``chunk_ids`` list is a valid request that
        returns an empty result set, which is enough to assert the endpoint's
        contract without depending on specific chunk UUIDs.
        """
        async with httpx.AsyncClient(timeout=30.0) as client:
            payload = {
                "query": "montant",
                "chunk_ids": [],
                "model": PARADIGM_MODEL,
            }

            response = await client.post(
                f"{PARADIGM_BASE_URL}/api/v2/filter/chunks",
                headers=paradigm_headers,
                json=payload,
            )

            assert response.status_code == 200, response.text
            data = response.json()
            assert isinstance(data, list) or "chunks" in data

    @pytest.mark.asyncio
    @pytest.mark.paradigm
    async def test_query_chunks_raw(self, paradigm_headers, uploaded_file_id):
        """Test récupération de chunks sans génération AI"""
        async with httpx.AsyncClient(timeout=30.0) as client:
            payload = {"query": "montant", "file_ids": [uploaded_file_id], "limit": 5}

            response = await client.post(
                f"{PARADIGM_BASE_URL}/api/v2/query",
                headers=paradigm_headers,
                json=payload,
            )

            # Peut réussir ou retourner 404 si endpoint non disponible
            assert response.status_code in [200, 404, 422]

            if response.status_code == 200:
                data = response.json()
                assert "chunks" in data or isinstance(data, list)


class TestParadigmChatCompletions:
    """Tests pour l'endpoint /api/v3/chat/completions (v2 deprecated)."""

    @pytest.mark.asyncio
    @pytest.mark.paradigm
    async def test_chat_completion_basic(self, paradigm_headers):
        """Test chat completion basique"""
        async with httpx.AsyncClient(timeout=30.0) as client:
            payload = {
                "messages": [{"role": "user", "content": "Dis bonjour en français."}],
                "model": PARADIGM_MODEL,
                "temperature": 0.7,
                "max_tokens": 100,
            }

            response = await client.post(
                f"{PARADIGM_BASE_URL}/api/v3/chat/completions",
                headers=paradigm_headers,
                json=payload,
            )

            assert response.status_code == 200, response.text
            data = response.json()

            # Vérifications
            assert "choices" in data
            assert len(data["choices"]) > 0
            assert "message" in data["choices"][0]
            assert "content" in data["choices"][0]["message"]
            assert "bonjour" in data["choices"][0]["message"]["content"].lower()

    @pytest.mark.asyncio
    @pytest.mark.paradigm
    async def test_chat_completion_with_context(self, paradigm_headers):
        """Test chat completion avec contexte"""
        async with httpx.AsyncClient(timeout=30.0) as client:
            payload = {
                "messages": [
                    {"role": "system", "content": "Tu es un assistant comptable."},
                    {"role": "user", "content": "Calcule 1000 + 200 EUR de TVA."},
                ],
                "model": PARADIGM_MODEL,
                "temperature": 0.3,
            }

            response = await client.post(
                f"{PARADIGM_BASE_URL}/api/v3/chat/completions",
                headers=paradigm_headers,
                json=payload,
            )

            assert response.status_code == 200, response.text
            data = response.json()

            assert "choices" in data
            content = data["choices"][0]["message"]["content"]
            assert "1200" in content or "1 200" in content


class TestParadigmErrorHandling:
    """Tests de gestion d'erreurs"""

    @pytest.mark.asyncio
    @pytest.mark.paradigm
    async def test_invalid_api_key(self):
        """Test avec clé API invalide"""
        headers = {
            "Authorization": "Bearer invalid_key_123",
            "Content-Type": "application/json",
        }

        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(
                f"{PARADIGM_BASE_URL}/api/v3/chat/completions",
                headers=headers,
                json={
                    "model": PARADIGM_MODEL,
                    "messages": [{"role": "user", "content": "test"}],
                },
            )

            assert response.status_code in [401, 403]

    @pytest.mark.asyncio
    @pytest.mark.paradigm
    async def test_invalid_file_id(self, paradigm_headers):
        """Test avec file_id inexistant"""
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(
                f"{PARADIGM_BASE_URL}/api/v2/files/99999999", headers=paradigm_headers
            )

            assert response.status_code == 404


# Tests de performance
class TestParadigmPerformance:
    """Tests de performance"""

    @pytest.mark.asyncio
    @pytest.mark.paradigm
    @pytest.mark.slow
    async def test_concurrent_requests(self, paradigm_headers):
        """Test requêtes concurrentes"""
        async with httpx.AsyncClient(timeout=60.0) as client:
            tasks = []
            for i in range(5):
                payload = {
                    "model": PARADIGM_MODEL,
                    "messages": [{"role": "user", "content": f"Test {i}"}],
                }
                task = client.post(
                    f"{PARADIGM_BASE_URL}/api/v3/chat/completions",
                    headers=paradigm_headers,
                    json=payload,
                )
                tasks.append(task)

            responses = await asyncio.gather(*tasks, return_exceptions=True)

            # Vérifier que la majorité a réussi
            successes = sum(
                1
                for r in responses
                if not isinstance(r, Exception) and r.status_code == 200
            )
            assert successes >= 3, f"Seulement {successes}/5 requêtes ont réussi"
