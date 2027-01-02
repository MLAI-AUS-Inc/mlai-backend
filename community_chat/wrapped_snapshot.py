"""One member's Wrapped numbers, taken once at opt-in and stored with the request.

The numbers come from the same code as the admin stat sheet
(``wrapped_stats_data.wrapped_people``), so a member's video shows what the
sheet would. That loader reads the whole roster, so it runs once per opt-in
and the result is stored rather than recomputed on each status poll.
"""

from __future__ import annotations

from .onboarding_models import CommunityMemberProfile
from .wrapped_stats import COLUMNS, FALLBACK_NAME
from .wrapped_stats_data import wrapped_people, year_bounds


def display_name(user):
    """The name for the video: the member's Chat profile name, then the account name."""
    profile = CommunityMemberProfile.objects.filter(user_id=user.pk).values_list("first_name", "last_name").first()
    for first, last in (profile or ("", ""), (user.first_name, user.last_name)):
        name = " ".join(f"{first or ''} {last or ''}".split())
        if name:
            return name
    return FALLBACK_NAME


def member_snapshot(user, year, now):
    """Return ({"year", "as_of", "columns"}, badge list) for one member.

    ``columns`` maps the stat sheet's headings to their values with empty
    cells left out. Standing columns are omitted: they rank a member within one
    export, so a one-member export would always say first. Badges follow the
    sheet's stricter rule: a published profile, and only badges others can see.
    """
    people, _ = wrapped_people(year, now, scope="members", member_ids=[str(user.community_chat_profile_id)])
    person = people[0] if people else None
    columns = {}
    badges = []
    if person is not None:
        columns = {heading: str(value(person)) for heading, value in COLUMNS if value(person)}
        badges = [
            {"id": badge["id"], "name": badge["name"], "awarded_on": badge["awarded_on"].isoformat()}
            for badge in person.shown_badges
        ]
    stats = {"year": year, "as_of": year_bounds(year, now)[1].isoformat(), "columns": columns}
    return stats, badges


def stat_cards(stats):
    """The member-facing list, in the sheet's column order."""
    columns = (stats or {}).get("columns") or {}
    return [{"label": heading, "value": columns[heading]} for heading, _ in COLUMNS if columns.get(heading)]
