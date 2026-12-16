"""The admin section and API share this check in addition to device verification."""
from django.conf import settings

from roo.permissions import mlai_admin_role


def can_manage_shop(user):
    return settings.SHOP_ADMIN_ENABLED and mlai_admin_role(user) in {"admin", "superuser"}
