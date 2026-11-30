"""Studio access on top of the existing verified Chat Admin session."""
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import models

from community_chat.admin_access import is_mlai_admin_request
from crm.access import crm_enabled


def sales_staff():
    """Explicitly enrolled active Studio staff, with the existing MLAI admin role."""
    user_ids = getattr(settings, "STUDIO_SALES_STAFF_IDS", ())
    return get_user_model().objects.filter(pk__in=user_ids, is_active=True).filter(
        models.Q(is_superuser=True) |
        models.Q(points_admin_profile__is_active=True, points_admin_profile__role__in=("admin", "committee"))
    ).distinct()


def studio_enabled():
    return crm_enabled() and getattr(settings, "STUDIO_SALES_ENABLED", False)


def actor_allowed(user):
    return studio_enabled() and getattr(user, "is_authenticated", False) and sales_staff().filter(pk=user.pk).exists()


def can_view_studio(request):
    return is_mlai_admin_request(request) and actor_allowed(request.user)
