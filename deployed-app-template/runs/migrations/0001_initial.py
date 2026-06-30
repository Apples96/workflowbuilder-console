"""Initial schema for the runs app.

Hand-written rather than ``makemigrations``-generated so the exported
tarball is ready to ``migrate`` immediately. The schema is fixed across
exports of any workflow — only the vendored ``workflow_package/``
changes between tarballs — so checking this in once is safe.
"""

from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    initial = True

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="WorkflowRun",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False)),
                ("user_input", models.TextField(blank=True, default="")),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("uploaded", "Uploaded"),
                            ("embedded", "Embedded"),
                            ("processing", "Processing"),
                            ("completed", "Completed"),
                            ("failed", "Failed"),
                        ],
                        default="pending",
                        max_length=32,
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("started_at", models.DateTimeField(blank=True, null=True)),
                ("finished_at", models.DateTimeField(blank=True, null=True)),
                ("plan_json", models.JSONField(blank=True, default=dict)),
                ("cells_trace_json", models.JSONField(blank=True, default=dict)),
                ("output_data_json", models.JSONField(blank=True, default=dict)),
                ("error_text", models.TextField(blank=True, default="")),
                (
                    "output_file",
                    models.FileField(
                        blank=True,
                        null=True,
                        upload_to="run_outputs/%Y/%m/%d/",
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=models.deletion.PROTECT,
                        related_name="workflow_runs",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "ordering": ("-created_at",),
            },
        ),
        migrations.CreateModel(
            name="UploadedFile",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False)),
                ("file", models.FileField(upload_to="run_inputs/%Y/%m/%d/")),
                ("filename", models.CharField(max_length=255)),
                ("paradigm_file_id", models.CharField(blank=True, max_length=64, null=True)),
                ("kind", models.CharField(blank=True, default="", max_length=64)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "run",
                    models.ForeignKey(
                        on_delete=models.deletion.CASCADE,
                        related_name="uploaded_files",
                        to="runs.workflowrun",
                    ),
                ),
            ],
            options={
                "ordering": ("created_at",),
            },
        ),
        migrations.AddIndex(
            model_name="workflowrun",
            index=models.Index(fields=["user", "-created_at"], name="runs_workfl_user_id_a89cc7_idx"),
        ),
        migrations.AddIndex(
            model_name="workflowrun",
            index=models.Index(fields=["status"], name="runs_workfl_status_8a4af7_idx"),
        ),
        migrations.AddIndex(
            model_name="uploadedfile",
            index=models.Index(fields=["run", "kind"], name="runs_upload_run_id_5b2dfb_idx"),
        ),
    ]
