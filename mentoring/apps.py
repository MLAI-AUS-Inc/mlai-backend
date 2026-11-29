from django.apps import AppConfig


class MentoringConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'mentoring'
    verbose_name = 'Vibe Mentoring'

    def ready(self):
        from . import introduction_worker  # noqa: F401: registers account-cascade cleanup
