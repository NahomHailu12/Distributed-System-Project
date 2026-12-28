from django.apps import AppConfig


class FreightPlatformConfig(AppConfig):
    name = "freight_platform"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self):
        from django.db.models.signals import pre_migrate

        from freight_platform.migration_policy import reject_backward_plan

        pre_migrate.connect(
            reject_backward_plan, dispatch_uid="freight_platform.forward_only", weak=False
        )
