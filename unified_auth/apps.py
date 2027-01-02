from django.apps import AppConfig


class UnifiedAuthConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'unified_auth'
    verbose_name = 'Unified Auth'

    def ready(self):
        from . import signals  # noqa: F401
