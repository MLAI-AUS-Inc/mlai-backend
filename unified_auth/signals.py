"""Revoke unified OAuth authority on password/version changes or deactivation."""
from django.contrib.auth import get_user_model
from django.db.models.signals import pre_save
from django.dispatch import receiver
from oauth2_provider.models import get_access_token_model, get_grant_model, get_refresh_token_model


def revoke_account_credentials(user_id, using="default"):
    """Remove the account’s OAuth grants and tokens in the caller’s transaction."""
    for model in (get_grant_model(), get_refresh_token_model(), get_access_token_model()):
        model.objects.using(using).filter(user_id=user_id).delete()


@receiver(pre_save, sender=get_user_model(), dispatch_uid='mlai.unified-auth.revoke-account')
def revoke_changed_account(sender, instance, using='default', update_fields=None, raw=False, **kwargs):
    fields = {'password', 'is_active'}
    if any(field.name == 'auth_version' for field in sender._meta.fields):
        fields.add('auth_version')
    if raw or not instance.pk or (update_fields is not None and not fields.intersection(update_fields)):
        return
    previous = sender.objects.using(using).filter(pk=instance.pk).values(*fields).first()
    if previous and any(previous[field] != getattr(instance, field) for field in fields):
        revoke_account_credentials(instance.pk, using=using)
