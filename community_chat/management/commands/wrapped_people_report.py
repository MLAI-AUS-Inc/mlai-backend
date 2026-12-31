"""Who the people route could not match, for the captain to confirm, and an operator's link.

Without arguments it prints, as JSON:

- ``waiting``: this year's requests waiting for a person (no tagged person
  has the member's name, or more than one does), with any candidates.
- ``audience`` (with ``--audience``): every member in the Wrapped audience
  without a request, and whether their name matches a tagged person.
- ``people_without_member``: named people no request (or, with
  ``--audience``, no audience member) matches.
- ``wrapped_to_delete``: members' Wrapped (or, with no Wrapped yet, only the
  name a photo match wrote) still to be deleted in media-intel after a
  withdrawal, a relink or an account deletion. ``kind`` is ``wrapped``,
  ``made_after`` (one whose making lost its answer, found by its person and
  time) or ``name``. ``state`` is ``pending`` (the worker tries it next),
  ``in_use`` (another live request still shows the Wrapped the worker would
  delete, ``made_after`` ones included, or, for a name alone, is linked to that
  person) or ``failed``: media-intel didn't confirm the last try (retried at
  ``due``), or more than one Wrapped could be the ``made_after`` one (an
  operator decides; never retried), or the name was dropped unconfirmed after
  30 days (``name_not_cleared``, with the ``person_id`` still carrying it; kept
  after its Wrapped is deleted, until an operator removes it). A
  ``made_after`` record is marked ``in_use_unknown`` when media-intel can't
  list its Wrapped, its state then coming from ``due`` alone. The worker
  deletes them with media-intel's ``delete_wrapped``.
- ``legacy_cuts_to_delete``: cuts made here for a request withdrawn before
  deletion was automatic. Listed only: delete them in media-intel's editor.

``--link REQUEST_ID PERSON_ID`` links a request to a tagged person and starts
it. To link a member who has not asked yet, name the person in media-intel's
People with the member's name instead; their request then matches by name.

Names are printed for the operator; this output never goes to a log or Slack.
"""

import json

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from community_chat import media_intel_shows as mi
from community_chat import wrapped, wrapped_people as people
from community_chat.wrapped_models import PEOPLE, WrappedRequest

State = WrappedRequest.State


def _candidates(found, directory):
    return [{"person_id": person, "name": directory["labels"].get(person, "")} for person in found]


class Command(BaseCommand):
    help = ("List Wrapped members with no or an ambiguous tagged person in media-intel, or link one (--link), and "
            "the Wrapped still to be deleted there.")

    def add_arguments(self, parser):
        parser.add_argument("--link", nargs=2, metavar=("REQUEST_ID", "PERSON_ID"),
                            help="Link a Wrapped request to a tagged person in media-intel and start it.")
        parser.add_argument("--audience", action="store_true",
                            help="Also check every member in the Wrapped audience who has not asked yet.")

    def handle(self, *, link=None, audience=False, **options):
        try:
            if link:
                row = people.set_link(None, link[0], link[1])
                row.refresh_from_db()
                self.stdout.write(json.dumps({"linked": str(row.pk), "state": row.state}, indent=2))
                return
            directory = people.directory()
        except wrapped.WrappedError as error:
            raise CommandError(f"{error.code}: {error.detail}") from None
        except mi.ShowError as error:
            raise CommandError(f"media-intel: {error.code}") from None
        except (ValueError, WrappedRequest.DoesNotExist):
            raise CommandError("That isn't a request id.") from None
        self.stdout.write(json.dumps(self._report(directory, audience), indent=2, default=str))

    def _report(self, directory, audience):
        rows = WrappedRequest.objects.filter(year=wrapped.year()).exclude(state=State.WITHDRAWN).select_related("user")
        matched, waiting, asked = set(), [], set()
        for row in rows:
            asked.add(row.user_id)
            show = row.show or {}
            if row.maker == PEOPLE and show.get("person_id"):
                matched.add(show["person_id"])
            if row.maker == PEOPLE and row.state == State.NEEDS_ATTENTION and row.failure_code in people.WAITING:
                result, found = people.match(people.member_names(row.user), directory)
                if result == "matched":
                    matched.add(found)
                waiting.append({
                    "request_id": str(row.pk), "name": row.display_name, "names": people.member_names(row.user),
                    "match": result,
                    "candidates": _candidates([found] if result == "matched" else found, directory),
                })
        report = {"year": wrapped.year(), "waiting": waiting}
        if audience:
            members = []
            for user in get_user_model().objects.filter(is_active=True).exclude(pk__in=asked).iterator():
                if not wrapped.in_audience(user):
                    continue
                names = people.member_names(user)
                result, found = people.match(names, directory)
                if result == "matched":
                    matched.add(found)
                    continue
                members.append({"user_id": str(user.pk), "names": names, "match": result,
                                "candidates": _candidates(found, directory)})
            report["audience"] = members
        report["people_without_member"] = [
            {"person_id": person, "name": name, "has_wrapped": bool(directory["cuts"].get(person))}
            for person, name in sorted(directory["labels"].items(), key=lambda item: item[1].casefold())
            if person not in matched
        ]
        report["wrapped_to_delete"] = people.deletions()
        existing = {cut["cut_id"] for cuts in directory["cuts"].values() for cut in cuts}
        report["legacy_cuts_to_delete"] = [
            {"cut_id": detail["cut_id"], "wrapped_id": detail.get("wrapped_id")}
            for detail in people.legacy_cuts_to_delete() if detail["cut_id"] in existing
        ]
        return report
