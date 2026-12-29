"""The end of a connection: nothing of ours opens a founder's code any more.

The list of what we changed there stays. It is what takes our work out if they come back, and it is all that tells our
articles from theirs. What we knew about their website is forgotten, so connecting again starts clean, and the pictures of
their pages are deleted. When the startup itself is deleted, the list goes too.
"""
from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from content_factory.models import OrganizationContentConfig, ResearchAutomation, ResearchAutomationStatus
from content_factory.website_models import WebsiteConnection, WebsiteConnectionOperation
from organizations.models import Organization

from .changes import what_is_on
from .models import WebsiteChange, WebsiteJob, WebsiteSetup

_DISCONNECTED = WebsiteConnection.State.DISCONNECTED
_KNOWN_NOTHING = {"facts": {}, "method": {}, "method_version": 0, "look": None, "prepared_commit": "", "prepared_at": None, "notes": ""}
#: What is left to do for the website of a startup that was deleted: its pictures.
_ERASE = "erase"


def lock(connection_id) -> None:
    """The startup first and its website after that, as whoever connects another one does. The writer reports on its runs
    meanwhile, and each report adds rows that belong to the startup. With the stronger lock it and we would wait for each
    other (no_key)."""
    startup = WebsiteConnection.objects.values_list("organization_id", flat=True).get(pk=connection_id)
    Organization.objects.select_for_update(no_key=True).only("pk").get(pk=startup)
    WebsiteConnection.objects.select_for_update(no_key=True).only("pk").get(pk=connection_id)


def end(job: WebsiteJob) -> None:
    """The last thing a disconnect does, saved together with its result. The founder pays for the topics that we send them, so
    those stop as well, until they want them again. A startup that has another website by now keeps them."""
    connection = WebsiteConnection.objects.get(pk=job.connection_id)
    theirs, now = OrganizationContentConfig.objects.filter(website_connection=connection), timezone.now()
    if connection.state != _DISCONNECTED and theirs.exists():
        daily = theirs.filter(daily_discovery_enabled=True).update(daily_discovery_enabled=False, updated_at=now)
        research = ResearchAutomation.objects.filter(organization=connection.organization_id, status=ResearchAutomationStatus.ACTIVE).update(
            status=ResearchAutomationStatus.PAUSED, updated_at=now)
        from .withdrawal import save_effects
        save_effects(job, daily=bool(daily), research=bool(research))
    let_go(connection)


@transaction.atomic
def let_go(connection: WebsiteConnection) -> None:
    """Whatever ended this connection: a disconnect, or another website that the founder chose."""
    from . import queue

    now = timezone.now()
    WebsiteConnection.objects.filter(pk=connection.pk).exclude(state=_DISCONNECTED).update(state=_DISCONNECTED, disconnected_at=now, updated_at=now)
    forget_keys([connection.pk])
    WebsiteSetup.objects.filter(connection=connection).update(**_KNOWN_NOTHING, updated_at=now)
    for job in queue.unfinished(connection, locked=True):
        queue.stop(job)
    WebsiteChange.objects.filter(connection=connection, state=WebsiteChange.WAITING).update(state=WebsiteChange.DROPPED, updated_at=now)


def forget_keys(connections) -> None:
    """A founder's own keys to GitHub, from before this app. Nothing uses them, and whoever takes back our access takes them back."""
    OrganizationContentConfig.objects.filter(website_connection__in=connections).update(
        github_token_encrypted="", github_refresh_token_encrypted="", updated_at=timezone.now())


@transaction.atomic
def erase(organization) -> None:
    """The startup was deleted. All that we know about its websites goes, and what is on them stays: that is the founder's own code.
    Their pictures go a little later (``tidy_up``), so of each connection an empty row is left that says so."""
    Organization.objects.select_for_update(no_key=True).only("pk").get(pk=organization.pk)
    theirs = list(WebsiteConnection.objects.select_for_update().filter(organization=organization).order_by("pk").values_list("pk", flat=True))
    WebsiteConnection.objects.filter(pk__in=theirs).delete()
    # Nobody hears of a bulk_create, and nobody connected anything.
    WebsiteConnection.objects.bulk_create(WebsiteConnection(pk=each, organization=organization, state=_DISCONNECTED) for each in theirs)
    WebsiteConnectionOperation.objects.bulk_create(
        WebsiteConnectionOperation(connection_id=each, generation=1, idempotency_key=f"{each}:{_ERASE}", action=_ERASE) for each in theirs)


def tidy_up(most: int = 5) -> int:
    """What was kept to look at, of websites that nobody is connected to any more, goes a little later: that is our storage's
    part, and it may be away. A few jobs a minute. Whoever connects again before that keeps the rest."""
    from . import files, queue

    left, deleted = list(queue.left_behind()[:most]), list(WebsiteConnectionOperation.objects.filter(action=_ERASE).order_by("created_at")[:most])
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
    for each in deleted:
        files.forget_all(each.connection_id)
        WebsiteConnection.objects.filter(pk=each.connection_id).delete()
    return len(left) + len(deleted)


@transaction.atomic
def follow(connection: WebsiteConnection) -> int:
    """This code was connected before, and a new connection was made for it, because another website came in between say.
    What we changed in it comes along, so that it can still be taken out, and with it the folder and the branch it is in."""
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
