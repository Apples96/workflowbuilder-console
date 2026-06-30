"""Deployed-app exporter.

Public surface:

- :func:`build_deployed_app_tarball` — given a saved-workflow row, return
  a ``.tar.gz`` ready to ``docker compose up``. Used by the
  ``/api/saved-workflows/{id}/export-deployed-app`` endpoint and is
  also factored so a ``manage.py export_deployed_app`` CLI is trivial
  to add later.

The exporter is read-only with respect to the workflowbuilder runtime
— it never mutates the saved workflow row, the in-memory workflow
executor, or the on-disk template. Every output is built fresh in a
temp dir and streamed back as a tarball.
"""

from .builder import (
    ExportContext,
    build_deployed_app_tarball,
    derive_export_context,
)

__all__ = [
    "ExportContext",
    "build_deployed_app_tarball",
    "derive_export_context",
]
