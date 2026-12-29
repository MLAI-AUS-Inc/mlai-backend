"""The one place where articles know about a founder's website.

Everything here may fail or be missing. An article is written, opened, changed
and kept all the same: only the picture of the website is then left out.
"""
from __future__ import annotations

from datetime import date
from functools import lru_cache
import logging
from typing import Any, Dict, Mapping, Optional

from django.apps import apps

from . import look

logger = logging.getLogger(__name__)
NOT_CONNECTED = {"state": "not_connected", "words": "", "action": None}
PLAIN_PAGE = {"not_connected": "This is a plain page. Connect your website to see your article as it will look there.",
              "one_press": "This is a plain page. Get your website ready to see your article as it will look there.",
              "getting_ready": "This is a plain page. Once your website is ready, you see your article here as it will look there."}
PLAIN_ELSE = "This is a plain page. On your website, your article will look like the rest of it."


def _adapter():
    if not apps.is_installed("website_adapter"):
        return None
    import website_adapter

    return website_adapter


def _publishing():
    from website_adapter import publishing

    return publishing


def connection_of(organization):
    from content_factory.models import OrganizationContentConfig

    config = OrganizationContentConfig.objects.select_related("website_connection").filter(organization=organization).first()
    return config.website_connection if config else None


@lru_cache(maxsize=4)
def _opened(setup_id: str, saved_at: str) -> look.Look:
    model = apps.get_model("website_adapter", "WebsiteSetup")
    return look.read(model.objects.filter(pk=setup_id).values_list("look", flat=True).first())


def connected(organization, *, include_older=False) -> bool:
    """Count new connections while preparing them. Only writing may also count an active older connection."""
    try:
        adapter, connection = _adapter(), connection_of(organization)
        if not adapter or not connection or connection.state == connection.State.DISCONNECTED:
            return False
        if adapter.on_new_path(connection):
            return True
        return (include_older and connection.organization_id == organization.pk
                and connection.state == connection.State.CONNECTED and not adapter.is_leaving(connection))
    except Exception:
        logger.exception("Whether a website is connected could not be read.")
        return False


def look_of(organization) -> look.Look:
    """How articles look on this startup's website, or the plain page."""
    try:
        if _adapter() is None:
            return look.PLAIN
        connection = connection_of(organization)
        setup = apps.get_model("website_adapter", "WebsiteSetup").objects.filter(connection=connection).only(
            "pk", "updated_at").first() if connection else None
        return _opened(str(setup.pk), str(setup.updated_at)) if setup else look.PLAIN
    except Exception:
        logger.exception("The look of a website could not be read; its articles show on the plain page.")
        return look.PLAIN


def renew_look(organization) -> bool:
    """Somebody reads an article, or will soon. When the founder has changed their design, ``look_of`` gives the new one a
    little later. True for as long as nobody knows yet, so that a page which is open asks again."""
    try:
        adapter, connection = _adapter(), connection_of(organization)
        return adapter is not None and connection is not None and adapter.on_new_path(connection) and adapter.renew_look(connection)
    except Exception:
        logger.exception("Nobody could be asked for the newest look of a website; its articles show in the one from before.")
        return False


def state_of(organization) -> Dict[str, Any]:
    """Where the website stands, in the words of the connect stage."""
    try:
        adapter, connection = _adapter(), connection_of(organization)
        if adapter is None or connection is None or not adapter.on_new_path(connection):
            return dict(NOT_CONNECTED)
        found = adapter.state_of(connection)
        return dict(found) if isinstance(found, Mapping) else {**NOT_CONNECTED, "state": str(found)}
    except Exception:
        logger.exception("The state of a website could not be read.")
        return {**NOT_CONNECTED, "state": "unknown"}


def notice(organization) -> str:
    """Why an article stands on the plain page, for the screen around it. Nothing when it looks like their website."""
    if look_of(organization).of_website:
        return ""
    return PLAIN_PAGE.get("one_press" if _one_press_away(organization) else state_of(organization)["state"], PLAIN_ELSE)


def _one_press_away(organization) -> bool:
    """Whether their website was connected before there was this path. It is one press away from being on it."""
    try:
        if _adapter() is None:
            return False
        from website_adapter.older import begins_here

        return begins_here(connection_of(organization))
    except Exception:
        logger.exception("Whether a website waits for its owner could not be read.")
        return False


def no_older_steps(connection, company_id) -> Optional[Dict[str, Any]]:
    """What the apps hear about a website where they ask how its older setup is going: nothing is left to do there, also while
    it waits for the one press that brings it to the new path. Otherwise the home and Articles pages say "Check your website",
    in the place of the founder's article, and some founders can't write one before that is done.
    """
    if _adapter() is None or connection is None:
        return None
    return {"version": 1, "mode": "legacy", "state": "done", "title": "Your website",
            "message": "MLAI looks after this website in a newer way now. Update your app to see it.",       # Only older apps show it.
            "companyId": str(company_id), "connectionId": str(connection.pk), "connectionGeneration": connection.generation,
            "configurationRevision": connection.configuration_version, "step": None, "action": None, "milestones": [], "evidence": [],
            **dict.fromkeys(("goalId", "target", "operationId", "updatedAt", "nextAttemptAt", "expectedTime"))}


def before_writing(config) -> Optional[Dict[str, str]]:
    """What a startup has to do about its website before it writes an article: ``{"words", "button"}``, or None when it can
    write, or when that can't be read."""
    try:
        adapter = _adapter()
        return adapter.before_writing(config) if adapter else None
    except Exception:
        logger.exception("Whether a startup can write yet could not be read.")
        return None


def start_check(organization, package: Mapping, user) -> Optional[str]:
    """Build and check an article on the website ahead of time. A website that is not ready is no reason to stop."""
    try:
        adapter, connection = _adapter(), connection_of(organization)
        if adapter is None or connection is None or not adapter.on_new_path(connection):
            return None
        return str(getattr(adapter.start_check(connection, package, user), "pk", "") or "") or None
    except Exception:
        logger.exception("The check of an article could not be started.")
        return None


def tried(article) -> Dict[str, Any]:
    """How far the built website with this article on it is, and which pages of that were kept: ``website_adapter.check_for``.
    Nothing where no website is connected, or when it can't be read."""
    from .publishing import version

    try:
        adapter, connection = _adapter(), connection_of(article.organization)
        if adapter is None or connection is None or not adapter.on_new_path(connection):
            return {}
        return adapter.check_for(connection, str(article.pk), version(article))
    except Exception:
        logger.exception("The built website with an article on it could not be read.")
        return {}


def reason_to_keep(article) -> str:
    """Why an article can't be deleted now, for the founder, or nothing when its website has nothing of it."""
    try:
        if _adapter() is None or connection_of(article.organization) is None:
            return ""
        on_it = _publishing().holds(article.organization, str(article.pk))
    except Exception:
        logger.exception("Whether an article is on its website could not be read, so it stays.")
        return "We can't tell just now whether this article is on your website. Try again in a few minutes."
    return "Take this article off your website first. Then you can delete it." if on_it else ""


def progress_of(article) -> Optional[Dict[str, str]]:
    """How far an article is that the founder published: ``state``, ``words`` and ``link``. None while it is only a draft."""
    try:
        if _adapter() is None or connection_of(article.organization) is None:
            return None
        return _publishing().progress(article.organization, article)
    except Exception:
        logger.exception("Whether an article is live could not be read.")
        return None


def live_since(article) -> str:
    """The day that an article carries on its website, such as 2026-12-24. Nothing while it isn't live."""
    try:
        if _adapter() is None or connection_of(article.organization) is None:
            return ""
        on_it = _publishing().Website(article.organization).newest(str(article.pk))
        return date.fromisoformat(str(on_it.made.get("date") or "")[:10]).isoformat() if on_it else ""
    except ValueError:
        return ""
    except Exception:
        logger.exception("The day an article went live could not be read.")
        return ""
