"""Limit community calendar access to one explicitly configured Luma connection."""

from django.conf import settings

from integrations.services.luma import COMMUNITY_CALENDARS, community_luma_keys


def community_connection_id(organization_id):
    """Return the opted-in connection ID for this organisation, or None."""
    org = getattr(settings, "LUMA_COMMUNITY_ORGANIZATION_ID", 0)
    source = getattr(settings, "LUMA_COMMUNITY_CONNECTION_ID", 0)
    if org > 0 and source > 0 and organization_id == org:
        return source
    return None


def luma_connection_key(connection):
    """Select a single credential, or the community sentinel for a verified pin.

    A transient sync error can be retried. A disconnected or re-keyed pin must
    never borrow another account's calendar. The historic external account ID
    may predate calendar IDs and is deliberately not an authority check.
    """
    if connection.provider != "luma" or connection.status not in {"connected", "syncing", "error"}:
        return ""
    token = str(connection.access_token or "").strip()
    pin = community_connection_id(connection.organization_id)
    if not token or pin is None or connection.pk != pin:
        return token
    # During retirement the stored legacy key may still identify the account,
    # but only the enabled keys may be used to contact Luma.
    legacy = str(getattr(settings, "LUMA_API_KEY", "") or "").strip()
    keys = community_luma_keys()
    if keys and (token == legacy or token in keys.values()):
        return COMMUNITY_CALENDARS
    return ""
