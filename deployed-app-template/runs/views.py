"""HTTP endpoints for the deployed workflow app.

All views require login (the only exceptions are ``/accounts/login/``
and ``/healthz``). Regular users only see their own runs; ``is_staff``
sees everything.
"""

from pathlib import Path

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import FileResponse, Http404, HttpResponse, HttpResponseRedirect
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django_q.tasks import async_task

from .forms import WorkflowRunForm
from .models import UploadedFile, WorkflowRun


def _runs_for(user):
    """Restrict the queryset by role.

    is_staff sees the full table; regular users see only the runs they
    own. Centralised so every view enforces the same rule.
    """
    qs = WorkflowRun.objects.select_related("user")
    if user.is_staff:
        return qs
    return qs.filter(user=user)


def healthz(request):
    """Unauthenticated liveness probe for nginx / docker-compose healthchecks."""
    return HttpResponse("ok", content_type="text/plain")


@login_required
def run_list(request):
    runs = _runs_for(request.user).all()
    return render(
        request,
        "runs/run_list.html",
        {
            "runs": runs,
            "workflow_name": settings.WORKFLOW_NAME,
        },
    )


@login_required
def run_detail(request, run_id):
    run = get_object_or_404(_runs_for(request.user), pk=run_id)
    return render(
        request,
        "runs/run_detail.html",
        {
            "run": run,
            "uploaded_files": run.uploaded_files.all(),
            "workflow_name": settings.WORKFLOW_NAME,
        },
    )


@login_required
def run_new(request):
    if request.method == "POST":
        form = WorkflowRunForm(request.POST, request.FILES)
        if form.is_valid():
            run = WorkflowRun.objects.create(
                user=request.user,
                user_input=form.cleaned_data.get("user_input", "") or "",
                status=WorkflowRun.Status.PENDING,
            )
            for slot in form.file_slots:
                f = form.cleaned_data.get(slot)
                if not f:
                    continue
                UploadedFile.objects.create(
                    run=run,
                    file=f,
                    filename=f.name,
                    kind=slot,
                )
            run.status = WorkflowRun.Status.UPLOADED
            run.save(update_fields=["status"])
            async_task("runs.tasks.run_workflow_task", run.pk)
            return HttpResponseRedirect(reverse("run_detail", args=[run.pk]))
    else:
        form = WorkflowRunForm()
    return render(
        request,
        "runs/run_new.html",
        {"form": form, "workflow_name": settings.WORKFLOW_NAME},
    )


@login_required
def run_report(request, run_id):
    """Render the run as PDF or DOCX via the vendored reporting package."""
    from datetime import datetime, timezone

    from django.http import HttpResponse, HttpResponseBadRequest

    from .reporting import (
        CellReport,
        InputFile,
        ReportPayload,
        render_report,
    )

    fmt = request.GET.get("format", "pdf").lower()
    if fmt not in ("pdf", "docx"):
        return HttpResponseBadRequest("format must be 'pdf' or 'docx'")

    run = get_object_or_404(_runs_for(request.user), pk=run_id)

    trace_payload = run.cells_trace_json or {}
    cells_raw = trace_payload.get("cells_trace") or []
    plan_meta = (trace_payload.get("plan_meta") or {}).get("cells") or []
    plan_by_name = {p.get("name"): p for p in plan_meta if isinstance(p, dict)}

    cells: list[CellReport] = []
    for i, raw in enumerate(cells_raw, start=1):
        if not isinstance(raw, dict):
            continue
        meta = plan_by_name.get(raw.get("name"), {})
        cells.append(
            CellReport(
                index=i,
                name=raw.get("name") or f"Cell {i}",
                description=meta.get("description") or "",
                layer=raw.get("layer")
                if isinstance(raw.get("layer"), int)
                else meta.get("layer"),
                layer_mode=raw.get("layer_mode")
                or meta.get("layer_mode")
                or "sequential",
                status=raw.get("status") or "completed",
                execution_time_seconds=raw.get("execution_time_seconds"),
                input_variables={
                    k: str(v) for k, v in (raw.get("input_variables") or {}).items()
                },
                output_variables={
                    k: str(v) for k, v in (raw.get("output_variables") or {}).items()
                },
                console_output=raw.get("console_output") or "",
                error=raw.get("error"),
            )
        )

    # Final output: outputs of the last execution layer (highest layer number).
    final_outputs: dict[str, str] = {}
    if cells:
        last_layer = max((c.layer or 0) for c in cells)
        for c in cells:
            if (c.layer or 0) == last_layer:
                final_outputs.update(c.output_variables)
    if not final_outputs and isinstance(run.output_data_json, dict):
        # Fallback for legacy runs: dump the flat context as the final output.
        final_outputs = {k: str(v) for k, v in run.output_data_json.items()}

    elapsed = None
    if run.started_at and run.finished_at:
        elapsed = (run.finished_at - run.started_at).total_seconds()

    payload = ReportPayload(
        workflow_name=settings.WORKFLOW_NAME,
        workflow_description="",
        workflow_id="",
        run_id=str(run.pk),
        user_input=run.user_input or "",
        input_files=[
            InputFile(filename=uf.filename, kind=uf.kind or "")
            for uf in run.uploaded_files.all()
        ],
        status=run.status,
        started_at=run.started_at,
        finished_at=run.finished_at,
        execution_time_seconds=elapsed,
        error_text=run.error_text or "",
        cells=cells,
        final_output_variables=final_outputs,
        generated_at=datetime.now(timezone.utc),
    )

    filename, data = render_report(payload, fmt)
    media = (
        "application/pdf"
        if fmt == "pdf"
        else "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    response = HttpResponse(data, content_type=media)
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@login_required
def protected_media(request, path):
    """Login-gated FileResponse for everything under MEDIA_ROOT.

    Lifted from LBPAM's `protected_media`. With S3 storage, swap this
    out for signed URLs — until then, all media is served through
    Django so we don't accidentally publish anything.
    """
    media_root = Path(settings.MEDIA_ROOT).resolve(strict=True)
    # Path.resolve() canonicalises the full path *including* symlinks, so
    # a symlink under MEDIA_ROOT pointing outside is rejected by the
    # is_relative_to check below — os.path.normpath alone would not
    # resolve symlinks and is therefore not safe on its own.
    # Bare `except OSError` covers FileNotFoundError (subclass) plus
    # ELOOP on symlink loops (Python 3.10+ raises OSError, not RuntimeError).
    try:
        file_path = (media_root / path).resolve(strict=True)
    except OSError:
        raise Http404()
    if not file_path.is_relative_to(media_root):
        raise Http404()
    if not file_path.is_file():
        raise Http404()

    # Authorise: user must own a run that references this file (or be staff).
    if not request.user.is_staff:
        relpath = str(file_path.relative_to(media_root))
        owns = (
            UploadedFile.objects.filter(file=relpath, run__user=request.user).exists()
            or WorkflowRun.objects.filter(
                output_file=relpath, user=request.user
            ).exists()
        )
        if not owns:
            raise Http404()

    return FileResponse(file_path.open("rb"))
