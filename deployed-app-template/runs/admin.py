"""Django admin registrations.

LBPAM-style filters: status + user + created_at give an admin enough
to find any run. Conditional readonly fields hide the heavy JSON
columns until a row is opened, so the changelist stays scannable.
"""

from django.contrib import admin

from .models import UploadedFile, WorkflowRun


class UploadedFileInline(admin.TabularInline):
    model = UploadedFile
    extra = 0
    readonly_fields = ("created_at", "paradigm_file_id")
    fields = ("kind", "filename", "file", "paradigm_file_id", "created_at")


@admin.register(WorkflowRun)
class WorkflowRunAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "status", "created_at", "finished_at")
    list_filter = ("status", "created_at", "user")
    search_fields = ("user__username", "user_input", "error_text")
    readonly_fields = (
        "created_at",
        "started_at",
        "finished_at",
        "plan_json",
        "cells_trace_json",
        "output_data_json",
        "error_text",
    )
    inlines = [UploadedFileInline]

    fieldsets = (
        (None, {"fields": ("user", "status", "user_input")}),
        ("Timing", {"fields": ("created_at", "started_at", "finished_at")}),
        ("Output", {"fields": ("output_file", "output_data_json")}),
        (
            "Trace / Plan",
            {
                "classes": ("collapse",),
                "fields": ("plan_json", "cells_trace_json", "error_text"),
            },
        ),
    )


@admin.register(UploadedFile)
class UploadedFileAdmin(admin.ModelAdmin):
    list_display = ("id", "run", "kind", "filename", "paradigm_file_id", "created_at")
    list_filter = ("kind", "created_at")
    search_fields = ("filename", "paradigm_file_id", "run__id")
    readonly_fields = ("created_at",)
