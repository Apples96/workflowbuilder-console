"""Persistent state for the deployed workflow app.

All data the user produces — runs, uploaded inputs, generated outputs —
lives in two tables here. The schema is deliberately fixed across
re-exports of the same workflow: only ``workflow_package/`` changes
between tarballs, never these models. That promise lets old runs stay
inspectable after the workflow is iterated on upstream.
"""

from django.conf import settings
from django.db import models


class WorkflowRun(models.Model):
    """One end-to-end execution of the vendored workflow.

    The status field follows LBPAM's state machine; ``pending`` ->
    ``uploaded`` -> ``embedded`` -> ``processing`` -> ``completed`` /
    ``failed``. ``cells_trace_json`` is filled from the returned context
    dict after ``execute_workflow`` returns; ``output_data_json`` mirrors
    the top-level result. ``output_file`` is a convenience slot for
    workflows that produce a single PDF / report — the wrapper attaches
    it iff the returned context has an ``output_file_path`` key.
    """

    class Status(models.TextChoices):
        PENDING = "pending"
        UPLOADED = "uploaded"
        EMBEDDED = "embedded"
        PROCESSING = "processing"
        COMPLETED = "completed"
        FAILED = "failed"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        # PROTECT, not CASCADE: deleting a user must not silently wipe
        # their audit trail of runs (and the cascade through UploadedFile
        # would also drop the input documents). Operators reassign or
        # explicitly delete runs first; the schema is frozen across
        # exports, so getting this default right matters.
        on_delete=models.PROTECT,
        related_name="workflow_runs",
    )
    user_input = models.TextField(blank=True, default="")
    status = models.CharField(
        max_length=32,
        choices=Status.choices,
        default=Status.PENDING,
    )

    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    plan_json = models.JSONField(default=dict, blank=True)
    cells_trace_json = models.JSONField(default=dict, blank=True)
    output_data_json = models.JSONField(default=dict, blank=True)
    error_text = models.TextField(blank=True, default="")

    output_file = models.FileField(
        upload_to="run_outputs/%Y/%m/%d/",
        null=True,
        blank=True,
    )

    class Meta:
        ordering = ("-created_at",)
        indexes = [
            models.Index(fields=["user", "-created_at"]),
            models.Index(fields=["status"]),
        ]

    def __str__(self) -> str:
        return f"Run #{self.pk} ({self.status})"


class UploadedFile(models.Model):
    """One input document attached to a WorkflowRun.

    The local FileField is the source of truth — ``paradigm_file_id`` is
    populated after each upload to Paradigm but treated as a *cache*, not
    as input. The wrapper task always re-uploads on each run, per the
    workflow-package contract.
    """

    run = models.ForeignKey(
        WorkflowRun,
        on_delete=models.CASCADE,
        related_name="uploaded_files",
    )
    file = models.FileField(upload_to="run_inputs/%Y/%m/%d/")
    filename = models.CharField(max_length=255)
    paradigm_file_id = models.CharField(max_length=64, null=True, blank=True)
    # Slot name from the workflow's expected_input_files (e.g. "dc4_file").
    kind = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("created_at",)
        indexes = [models.Index(fields=["run", "kind"])]

    def __str__(self) -> str:
        return f"{self.kind or 'file'}: {self.filename}"
