from django.apps import AppConfig


class PointsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'roo'
    verbose_name = 'Roo Points System'

    def ready(self):
        from . import coworking_calendar  # noqa: F401  Registers the deploy check.
