from django.apps import AppConfig


class AgentRuntimeConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "agent_runtime"

    def ready(self):
        from django.db.models.signals import post_delete, post_save

        from . import mention_directory
        from .models import AgentGrant, AgentInstallation

        # The @ list's agent rows change whenever an agent or its grant does.
        for model in (AgentInstallation, AgentGrant):
            post_save.connect(mention_directory.clear_cache, sender=model,
                              dispatch_uid=f"mention-directory-agents-{model.__name__}-save")
            post_delete.connect(mention_directory.clear_cache, sender=model,
                                dispatch_uid=f"mention-directory-agents-{model.__name__}-delete")
