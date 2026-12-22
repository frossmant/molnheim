from django.apps import AppConfig
from django.db.models.signals import post_migrate


class ComputesConfig(AppConfig):
    name = "computes"
    default_auto_field = "django.db.models.AutoField"

    def ready(self):
        # the computes of WEBVIRTCLOUD_COMPUTES (computes/from_env.py)
        from computes.from_env import add_computes

        post_migrate.connect(add_computes, sender=self)
