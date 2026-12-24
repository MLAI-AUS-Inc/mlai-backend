"""The end of a connection: nothing of ours opens a founder's code any more.

The list of what we changed there stays. It is what takes our work out if they come back, and it is all that tells our
articles from theirs. What we knew about their website is forgotten, so connecting again starts clean, and the pictures of
their pages are deleted.
"""
from __future__ import annotations

from django.contrib.auth.models import AnonymousUser
from django.db import transaction
from django.utils import timezone

from content_factory.models import OrganizationContentConfig
from content_factory.website_models import WebsiteConnection
from organizations.models import Organization

from .changes import what_is_on
from .models import WebsiteChange, WebsiteJob, WebsiteSetup

_KNOWN_NOTHING = {"facts": {}, "method": {}, "method_version": 0, "look": None, "prepared_commit": "", "prepared_at": None, "notes": ""}


def lock(connection_id) -> None:
    """Older code locks the startup first and its website after that, so whoever ends a connection does the same. The
    writer reports on its runs meanwhile, and each report adds rows that belong to the startup. With the stronger lock it
    and we would wait for each other (no_key)."""
    startup = WebsiteConnection.objects.values_list("organization_id", flat=True).get(pk=connection_id)
    Organization.objects.select_for_update(no_key=True).only("pk").get(pk=startup)
    WebsiteConnection.objects.select_for_update(no_key=True).only("pk").get(pk=connection_id)


def end(job: WebsiteJob) -> None:
    """The last thing a disconnect does, saved together with its result. The older code forgets every key, stops what it
    has running on this website and gives the founder their points back."""
    from content_factory.website_connections import contract_for
    from content_factory.website_disconnect import start_disconnect

    connection = WebsiteConnection.objects.select_related("organization").get(pk=job.connection_id)
    config = OrganizationContentConfig.objects.select_related("website_connection").filter(organization_id=connection.organization_id).first()
    if config and config.website_connection_id == connection.pk and connection.state != WebsiteConnection.State.DISCONNECTED:
        start_disconnect(config, user=job.asked_by or AnonymousUser(), data={**contract_for(connection), "remove_setup": False})
    else:                                           # It ended already, or the startup has another website by now.
        WebsiteConnection.objects.filter(pk=connection.pk).exclude(state=WebsiteConnection.State.DISCONNECTED).update(
            state=WebsiteConnection.State.DISCONNECTED, disconnected_at=timezone.now(), updated_at=timezone.now())
        let_go(connection)


@transaction.atomic
def let_go(connection: WebsiteConnection) -> None:
    """Whatever ended this connection. Older code calls it too, when a startup gets another website or is removed."""
    from . import queue

    WebsiteSetup.objects.filter(connection=connection).update(**_KNOWN_NOTHING, updated_at=timezone.now())
    for job in queue.unfinished(connection, locked=True):
        queue.stop(job)
    WebsiteChange.objects.filter(connection=connection, state=WebsiteChange.WAITING).update(state=WebsiteChange.DROPPED, updated_at=timezone.now())


def tidy_up(most: int = 5) -> int:
    """What was kept to look at, of websites that nobody is connected to any more, goes a little later: that is our storage's
    part, and it may be away. A few jobs a minute. Whoever connects again before that keeps the rest."""
    from . import files, queue

    left = list(queue.left_behind()[:most])
    for job in left:
        folder = files.folder_of(job)
        files.forget(job)
        with transaction.atomic():
            queue.lock(job.connection_id)
            queue.emptied(job, files.without(job.result, folder))
            # Our changes may belong to a newer connection by now, see ``follow``.
            rows = WebsiteChange.objects.filter(connection__organization=job.connection.organization_id, checked__has_any_keys=files.KEPT)
            for row in rows.select_for_update(of=("self",)).defer("contents"):
                kept = files.without(row.checked, folder)
                if kept != row.checked:
                    WebsiteChange.objects.filter(pk=row.pk).update(checked=kept)
    return len(left)


@transaction.atomic
def follow(connection: WebsiteConnection) -> int:
    """This code was connected before, and a new connection was made for it, because another website came in between say.
    What we changed in it comes along, so that it can still be taken out, and with it the folder and the branch it is in.
    A website that this app looked after stays with it, whatever the switch for new ones says."""
    if not connection.repository_id or WebsiteChange.objects.filter(connection=connection).exists():
        return 0
    before = WebsiteConnection.objects.filter(organization=connection.organization_id, repository_id=connection.repository_id, website_changes__isnull=False)
    before = before.exclude(pk=connection.pk).order_by("-created_at").first()
    if before is None:
        return 0
    rows = WebsiteChange.objects.filter(connection=before)
    if any(row.made.get("files") for row in what_is_on(rows.defer("contents", "checked"))):
        connection.app_root, connection.branch = before.app_root, before.branch
        connection.save(update_fields=["app_root", "branch", "updated_at"])
    if WebsiteSetup.objects.filter(connection=before).exists():
        WebsiteSetup.objects.get_or_create(connection=connection)
    return rows.update(connection=connection)
