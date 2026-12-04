from django.apps import AppConfig


class GenericHackathonsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'generic_hackathons'

    def ready(self):
        from . import signals  # noqa: F401 - connects the team join receiver
