"""
Build Claude content from a workflow-description source.

The first section of the Workflow Builder lets a user describe their workflow
either by typing text or by uploading a document (PDF, Word, txt, or md). Both
converge here on a single representation: the value passed as the enhancer's
``messages[0].content``.

Text-like inputs (typed text, ``.txt``, ``.md``) are returned as a plain string,
which the enhancer wraps as ``"Raw workflow description: …"`` exactly as before.
Binary, visually-rich inputs (``.pdf``; ``.docx`` after conversion) are returned
as a list of Claude content blocks — a native ``document`` block plus a short
text block pointing the enhancer at it — so Claude reads tables, diagrams, and
images directly via PDF vision.

Every failure mode is explicit (``DescriptionDocumentError``); nothing silently
degrades. In particular, ``.docx`` requires LibreOffice (``soffice``) on the
server: if it is absent (e.g. a serverless runtime) the error says so rather than
falling back to lossy text extraction.
"""

import base64
import binascii
import logging
import os
import shutil
import subprocess
import tempfile
from typing import List, Optional, Union

from ..models import DescriptionDocument

logger = logging.getLogger(__name__)

# Claude's per-request payload cap is 32 MB. The document is base64-encoded into
# the request (~33% larger) alongside the system prompt and JSON overhead, so a
# raw document right at 32 MB would blow the request limit deep inside
# messages.create(). Cap decoded bytes at 20 MB so the encoded payload (~27 MB)
# plus prompt comfortably fits — and the limit is enforced here, up front.
MAX_DOCUMENT_BYTES = 20 * 1024 * 1024

# soffice headless conversion of a small description doc is fast; bound it anyway
# so a wedged LibreOffice process can't hang the request indefinitely.
_SOFFICE_TIMEOUT_SECONDS = 60

# Extensions whose contents are the description as plain text.
_TEXT_EXTENSIONS = {".txt", ".md"}


class DescriptionDocumentError(Exception):
    """A description document could not be turned into Claude content.

    Carries an HTTP ``status_code`` so the endpoint can translate it into an
    ``HTTPException`` without this module importing FastAPI.
    """

    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


def build_enhancer_content(
    description: Optional[str],
    document: Optional[DescriptionDocument],
) -> Union[str, List[dict]]:
    """Turn a description source into the enhancer's user-message content.

    Exactly one of ``description`` / ``document`` is expected (the request model
    already enforces this). Returns a plain string for text-like input or a list
    of Claude content blocks for an uploaded PDF/Word document.
    """
    if document is not None:
        return _build_document_content(document)
    if description and description.strip():
        return description
    # Defensive: the request validator should make this unreachable.
    raise DescriptionDocumentError(
        422, "No workflow description provided (neither text nor document)."
    )


def _build_document_content(document: DescriptionDocument) -> Union[str, List[dict]]:
    raw = _decode(document.content_base64)
    if not raw:
        raise DescriptionDocumentError(422, "Uploaded description document is empty.")
    if len(raw) > MAX_DOCUMENT_BYTES:
        raise DescriptionDocumentError(
            413,
            "Description document is too large ({} MB); the maximum is {} MB.".format(
                round(len(raw) / 1024 / 1024, 1), MAX_DOCUMENT_BYTES // 1024 // 1024
            ),
        )

    ext = _extension(document.filename)

    if ext in _TEXT_EXTENSIONS:
        return _decode_text(raw)

    if ext == ".pdf":
        return _pdf_blocks(raw)

    if ext == ".docx":
        return _pdf_blocks(_docx_to_pdf(raw))

    raise DescriptionDocumentError(
        400,
        "Unsupported description document type '{}'. Supported: .pdf, .docx, "
        ".txt, .md.".format(ext or document.filename),
    )


def _pdf_blocks(pdf_bytes: bytes) -> List[dict]:
    """Wrap PDF bytes as a Claude document block plus a pointer text block."""
    if not pdf_bytes.startswith(b"%PDF"):
        raise DescriptionDocumentError(
            422, "Converted/uploaded file is not a valid PDF document."
        )
    data = base64.standard_b64encode(pdf_bytes).decode("ascii")
    return [
        {
            "type": "document",
            "source": {
                "type": "base64",
                "media_type": "application/pdf",
                "data": data,
            },
        },
        {
            "type": "text",
            "text": "The workflow description is contained in the attached document.",
        },
    ]


def _decode(content_base64: str) -> bytes:
    try:
        return base64.b64decode(content_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise DescriptionDocumentError(
            400, "Description document is not valid base64: {}".format(exc)
        )


def _decode_text(raw: bytes) -> str:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DescriptionDocumentError(
            422, "Text description document is not valid UTF-8: {}".format(exc)
        )
    if not text.strip():
        raise DescriptionDocumentError(422, "Text description document is empty.")
    return text


def _extension(filename: str) -> str:
    return os.path.splitext(filename or "")[1].lower()


def _soffice_binary() -> Optional[str]:
    return shutil.which("soffice") or shutil.which("libreoffice")


def _docx_to_pdf(docx_bytes: bytes) -> bytes:
    """Convert .docx bytes to PDF via headless LibreOffice.

    LibreOffice renders embedded tables, images, and charts into the PDF, so they
    remain visible to Claude's PDF vision. Raises ``DescriptionDocumentError`` if
    LibreOffice is unavailable or the conversion produces no PDF — never returns
    lossily-extracted text.
    """
    soffice = _soffice_binary()
    if soffice is None:
        # 503, not 500: this is an environment capability gap (the runtime lacks
        # LibreOffice), not a server crash — it shouldn't page as one. Production
        # Docker bundles libreoffice-writer-nogui; this fires on bare dev runtimes.
        raise DescriptionDocumentError(
            503,
            "Word (.docx) upload requires LibreOffice (soffice) on the server, "
            "which is not installed in this runtime. Convert the document to PDF "
            "and upload that instead, or deploy on a runtime that bundles "
            "LibreOffice.",
        )

    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "description.docx")
        # Isolate the LibreOffice user profile per call: avoids a shared-profile
        # lock when conversions run concurrently and works on read-only homes.
        profile = "file://" + os.path.join(tmp, "lo_profile")
        with open(src, "wb") as fh:
            fh.write(docx_bytes)
        try:
            result = subprocess.run(
                [
                    soffice,
                    "-env:UserInstallation=" + profile,
                    "--headless",
                    "--convert-to",
                    "pdf",
                    "--outdir",
                    tmp,
                    src,
                ],
                capture_output=True,
                timeout=_SOFFICE_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            raise DescriptionDocumentError(
                422,
                "LibreOffice timed out converting the .docx to PDF after {}s.".format(
                    _SOFFICE_TIMEOUT_SECONDS
                ),
            )

        out = os.path.join(tmp, "description.pdf")
        if result.returncode != 0 or not os.path.exists(out):
            stderr = (result.stderr or b"").decode("utf-8", "replace").strip()
            logger.error(
                "soffice docx->pdf failed: rc=%s %s", result.returncode, stderr
            )
            raise DescriptionDocumentError(
                422,
                "Failed to convert the Word document to PDF. It may be corrupt or "
                "password-protected.",
            )
        with open(out, "rb") as fh:
            return fh.read()
