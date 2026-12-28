"""Prevent rollback past the shared tables without rewriting migration history."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("freight_platform", "0001_initial")]
    operations = [migrations.RunPython(migrations.RunPython.noop)]
