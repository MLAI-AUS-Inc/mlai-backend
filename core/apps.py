from django.apps import AppConfig

class CoreConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'core'

    def ready(self):
        # Every admin.py is imported by now (django.contrib.admin is listed
        # before core and autodiscovers in its own ready()).
        from . import admin_hygiene

        admin_hygiene.apply()
        from django.conf import settings
        if getattr(settings, 'MLAI_UNIFIED_AUTH_ENABLED', False):
            from . import unified_auth_signals  # noqa: F401
