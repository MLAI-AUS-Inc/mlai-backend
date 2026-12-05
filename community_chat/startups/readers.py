"""The one place that decides who may read a startup update in the feed.

Community and Public updates: any signed-in member, as before. Private
updates: the startup's own team in their workspace, plus people the founder
invited (``founder_tools.update_viewers``). Unknown levels never admit.
"""
from founder_tools import update_viewers
from founder_tools.membership import companies_for_user

from .publication import approved_private, approved_updates


def private_organizations(user):
    """Startups that shared their Private updates with this person, minus their own."""
    if user is None or not getattr(user, "is_authenticated", False):
        return set()
    ids = update_viewers.organizations_shared_with(user)
    if not ids:
        return set()
    own = set(companies_for_user(user).exclude(organization_id__isnull=True).values_list("organization_id", flat=True))
    return ids - own


def readable_updates(user):
    """Shared updates plus Private updates of startups that invited this person."""
    shared = approved_updates("community", "public")
    organizations = private_organizations(user)
    if not organizations:
        return shared, set()
    return shared | approved_private(organization_ids=organizations), organizations
