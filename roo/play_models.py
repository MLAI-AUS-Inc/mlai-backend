"""Only a token digest is retained for Play replay and refund reconciliation."""
from django.conf import settings
from django.db import models


class GooglePlayPurchase(models.Model):
    fingerprint = models.CharField(max_length=64, primary_key=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    owner = models.CharField(max_length=64)
    product = models.CharField(max_length=100)
    test = models.BooleanField()
    granted_microroo = models.PositiveBigIntegerField()
    grant_ledger = models.ForeignKey(
        "roo.Ledger", null=True, on_delete=models.SET_NULL, related_name="play_grants",
    )
    reversal_ledger = models.ForeignKey(
        "roo.Ledger", null=True, on_delete=models.SET_NULL, related_name="play_reversals",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    consumed_at = models.DateTimeField(null=True)
    refunded_at = models.DateTimeField(null=True)
