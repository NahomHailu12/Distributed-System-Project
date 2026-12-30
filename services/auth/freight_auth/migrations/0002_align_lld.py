import datetime

import django.db.models.deletion
import django.db.models.expressions
import django.db.models.functions.datetime
from django.contrib.postgres.operations import CITextExtension
from django.db import migrations, models

import freight_auth.models


class Migration(migrations.Migration):
    dependencies = [
        ("freight_auth", "0001_initial"),
    ]

    operations = [
        CITextExtension(),
        migrations.RemoveConstraint(
            model_name="signingkey",
            name="signing_key_status_valid",
        ),
        migrations.RemoveConstraint(
            model_name="user",
            name="users_username_lower_unique",
        ),
        migrations.RenameField("serviceclient", "active", "is_active"),
        migrations.RenameField("signingkey", "retired_at", "retire_after"),
        migrations.RenameField("user", "active", "is_active"),
        migrations.AlterField(
            model_name="serviceclient",
            name="is_active",
            field=models.BooleanField(db_default=True, default=True),
        ),
        migrations.AlterField(
            model_name="user",
            name="is_active",
            field=models.BooleanField(db_default=True, default=True),
        ),
        migrations.AddField(
            model_name="user",
            name="updated_at",
            field=models.DateTimeField(auto_now=True),
        ),
        migrations.AlterField(
            model_name="refreshtoken",
            name="expires_at",
            field=models.DateTimeField(
                db_default=django.db.models.expressions.CombinedExpression(
                    django.db.models.functions.datetime.Now(),
                    "+",
                    models.Value(datetime.timedelta(days=7)),
                )
            ),
        ),
        migrations.AlterField(
            model_name="refreshtoken",
            name="replaced_by",
            field=models.OneToOneField(
                db_column="replaced_by",
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="freight_auth.refreshtoken",
            ),
        ),
        migrations.AlterField(
            model_name="refreshtoken",
            name="token_hash",
            field=models.TextField(unique=True),
        ),
        migrations.AlterField(
            model_name="serviceclient",
            name="client_id",
            field=models.TextField(primary_key=True, serialize=False),
        ),
        migrations.AlterField(
            model_name="serviceclient",
            name="role",
            field=models.TextField(default="SERVICE"),
        ),
        migrations.AlterField(
            model_name="signingkey",
            name="kid",
            field=models.TextField(primary_key=True, serialize=False),
        ),
        migrations.AlterField(
            model_name="signingkey",
            name="status",
            field=models.TextField(default="ACTIVE"),
        ),
        migrations.AlterField(
            model_name="user",
            name="role",
            field=models.TextField(),
        ),
        migrations.AlterField(
            model_name="user",
            name="username",
            field=freight_auth.models.UsernameField(unique=True),
        ),
        migrations.AddConstraint(
            model_name="signingkey",
            constraint=models.CheckConstraint(
                condition=models.Q(("status__in", ["ACTIVE", "RETIRING", "RETIRED"])),
                name="signing_key_status_valid",
            ),
        ),
        migrations.RunPython(migrations.RunPython.noop),
    ]
