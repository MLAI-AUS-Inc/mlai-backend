"""Which desktop app build each signed-in installation runs."""

from django.conf import settings
from django.db import models


class DesktopInstall(models.Model):
    """One MLAI Chat desktop installation, updated by its daily heartbeat.

    Keyed by the account session's installation id, so a reinstall or a new
    sign-in on the same computer is one row. Only the platform, chip and app
    version are stored: no device name, IP or hardware identifier.
    """

    installation_id = models.UUIDField(unique=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="community_chat_desktop_installs",
    )
    os = models.CharField(max_length=16)
    arch = models.CharField(max_length=16)
    app_version = models.CharField(max_length=40)
    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(db_index=True)

    class Meta:
        verbose_name = "desktop install"
        indexes = [
            models.Index(fields=("os", "arch", "app_version"), name="chat_desktop_install_build"),
        ]

    def __str__(self):
        return f"{self.os}/{self.arch} {self.app_version}"
