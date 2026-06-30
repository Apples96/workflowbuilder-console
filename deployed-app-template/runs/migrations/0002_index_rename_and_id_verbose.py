"""State-only migration that absorbs Django index-naming and BigAutoField
verbose_name churn — keeps `makemigrations --check --dry-run` green on
every fresh export.

The three ``RenameIndex`` ops emit ``ALTER INDEX ... RENAME TO ...`` (a fast
catalog-only operation on Postgres / drop-and-recreate on SQLite); the two
``AlterField`` ops on the BigAutoField PKs are pure Python-state changes
and emit no SQL. All five are stable across re-applies thanks to Django's
``django_migrations`` table, so the same tarball is safe to ship to both
fresh deploys and existing operators upgrading from a 0001-only DB.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("runs", "0001_initial"),
    ]

    operations = [
        migrations.RenameIndex(
            model_name="uploadedfile",
            new_name="runs_upload_run_id_ce1d9e_idx",
            old_name="runs_upload_run_id_5b2dfb_idx",
        ),
        migrations.RenameIndex(
            model_name="workflowrun",
            new_name="runs_workfl_user_id_8b3e0e_idx",
            old_name="runs_workfl_user_id_a89cc7_idx",
        ),
        migrations.RenameIndex(
            model_name="workflowrun",
            new_name="runs_workfl_status_239584_idx",
            old_name="runs_workfl_status_8a4af7_idx",
        ),
        migrations.AlterField(
            model_name="uploadedfile",
            name="id",
            field=models.BigAutoField(
                auto_created=True,
                primary_key=True,
                serialize=False,
                verbose_name="ID",
            ),
        ),
        migrations.AlterField(
            model_name="workflowrun",
            name="id",
            field=models.BigAutoField(
                auto_created=True,
                primary_key=True,
                serialize=False,
                verbose_name="ID",
            ),
        ),
    ]
