"""Studio access on top of the existing verified Chat Admin session."""
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import models

from crm.access import crm_enabled


def sales_staff():
    """Active accounts with the strict MLAI admin role, not committee-only."""
    return get_user_model().objects.filter(is_active=True).filter(
        models.Q(is_superuser=True) |
        models.Q(points_admin_profile__is_active=True, points_admin_profile__role="admin")
    ).distinct()


def studio_enabled():
    return crm_enabled() and getattr(settings, "STUDIO_SALES_ENABLED", False)


def actor_allowed(user):
    return studio_enabled() and getattr(user, "is_authenticated", False) and sales_staff().filter(pk=user.pk).exists()


def can_assign(user):
    """Separate Studio lead-manager capability; never promote a user globally."""
    return bool(
        getattr(user, "is_superuser", False)
        or getattr(user, "pk", None) in getattr(settings, "STUDIO_SALES_LEAD_MANAGER_IDS", ())
    )


def assigned_only(user):
    return bool(getattr(settings, "STUDIO_SALES_ASSIGNED_ONLY_ENABLED", False)) and not can_assign(user)
