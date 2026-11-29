"""Event rules (``events.*``). First wave: the first verified check-in. Auto+ (B10a): RSVP, team, diagnosis.

Check-in rules page historical facts by check-in time. Live scans page
attendance changes by write time and recompute earned dates across both
attendance and verified CRM history.
"""

from .base import (
    CountRule, FirstRule, Hit, Reversal, ReversibleCountRule, ReversibleFirstRule, Rule, Source, reason_for,
)


class FirstCheckin(Rule):
    """``hello.attend``: the member's first verified event check-in."""

    id = "events.first_checkin"
    version = 2
    badge_ids = ("hello.attend",)

    def source_model(self):
        from ...models import VolunteerAttendance

        return VolunteerAttendance

    def scan(self, *, after, until, limit):
        from .. import checkins

        after_at, after_pk = after if after is not None else (None, None)
        rows = checkins.scan_attendance(after_at=after_at, after_pk=after_pk, until=until, limit=limit + 1)
        more = len(rows) > limit
        rows = rows[:limit]
        cursor = (rows[-1].checked_in_at, rows[-1].pk) if rows else None
        first_at = {}
        for row in rows:
            first_at.setdefault(row.user_id, row.checked_in_at)
        earlier = set()
        if first_at:
            from django.db.models import Min

            earliest = dict(
                checkins.attendance_queryset().filter(user_id__in=sorted(first_at))
                .values("user_id").annotate(first=Min("checked_in_at")).order_by("user_id")
                .values_list("user_id", "first")[:len(first_at)]
            )
            earlier = {uid for uid, at in first_at.items() if earliest.get(uid) is not None and earliest[uid] < at}
            for item in checkins.crm_history_checkins(set(first_at) - earlier, until=until):
                if item.checked_in_at < first_at[item.user_id]:
                    earlier.add(item.user_id)
        hits, seen = [], set()
        for row in rows:
            if row.user_id in seen or row.user_id in earlier:
                continue
            seen.add(row.user_id)
            hits.append(Hit(row.user_id, "hello.attend", None, row.checked_in_at,
                            f"volunteer.attendance:{row.pk}", reason_for("hello.attend")))
        return hits, cursor, more

    def reversals(self, *, holders):
        """Every verified check-in was removed."""
        from .. import checkins

        user_ids = {user_id for user_id, _, _ in holders}
        if not user_ids:
            return []
        counts = checkins.checkin_counts(user_ids)
        return [Reversal(user_id, badge_id, tier, "attendance_removed")
                for user_id, badge_id, tier in holders if not counts.get(user_id)]

    def scan_live(self, *, after, until, limit):
        from .. import checkins

        users, cursor, more = checkins.changed_attendees(after, until, limit)
        hits = [Hit(item.user_id, "hello.attend", None, item.checked_in_at, _checkin_ref(item),
                    reason_for("hello.attend"))
                for item in checkins.iter_verified_checkins(users, until=until, per_member=1)]
        return hits, cursor, more

    def history_hits(self, *, until, since=None):
        """Members whose first verified check-in is in CRM history (backfill only)."""
        from .. import checkins

        return [Hit(item.user_id, "hello.attend", None, item.checked_in_at, _checkin_ref(item),
                    reason_for("hello.attend"))
                for item in checkins.iter_verified_checkins(until=until, per_member=1) if item.source == "crm"]


def _checkin_ref(item):
    label = "crm.eventregistration" if item.source == "crm" else "volunteer.attendance"
    return f"{label}:{item.pk}"


def _attendance_model():
    from ...models import VolunteerAttendance

    return VolunteerAttendance


class CheckedIn(ReversibleCountRule):
    """``event.regular``: distinct events checked in, from attendance and pre-``AUTO_SYNC_FROM`` CRM history.

    Pages read attendance; counts read both sources (``checkins``), in every
    mode, so the backfill and a live reversal pass count the same check-ins.
    """

    id = "events.checked_in"
    version = 2
    tiered_badge = "event.regular"
    reason_code = "attendance_removed"

    def sources(self):
        from ..checkins import attendance_queryset

        return (Source("volunteer.attendance", _attendance_model,
                       attendance_queryset,
                       ts="checked_in_at", user="user_id", unit="event_id"),)

    def counted(self, user_ids, *, upto=None):
        from datetime import timedelta

        from .. import checkins

        top = self.top()
        units = self.ranked_units(user_ids, top=top, upto=upto)
        history = checkins.crm_history_checkins(user_ids, until=upto + timedelta(microseconds=1) if upto else None)
        for item in history:
            known = dict((unit, at) for at, unit in units.get(item.user_id, []))
            if item.event_id not in known or item.checked_in_at < known[item.event_id]:
                known[item.event_id] = item.checked_in_at
                units[item.user_id] = sorted(((at, unit) for unit, at in known.items()),
                                             key=lambda pair: (pair[0], str(pair[1])))[:top]
        return units

    def _attendance_hits(self, users, until, *, crm_only=False):
        from .. import checkins

        from collections import Counter

        thresholds = {threshold: tier for _, threshold, tier in self.targets()}
        counts = Counter()
        hits = []
        for item in checkins.iter_verified_checkins(users, until=until, per_member=max(thresholds)):
            counts[item.user_id] += 1
            tier = thresholds.get(counts[item.user_id])
            if tier is not None and (not crm_only or item.source == "crm"):
                hits.append(Hit(item.user_id, self.tiered_badge, tier, item.checked_in_at, _checkin_ref(item),
                                reason_for(self.tiered_badge, tier)))
        return hits

    def scan_live(self, *, after, until, limit):
        from .. import checkins

        users, cursor, more = checkins.changed_attendees(after, until, limit)
        return self._attendance_hits(users, until), cursor, more

    def history_hits(self, *, until, since=None):
        """Tier crossings made by a CRM history check-in (backfill only)."""
        return self._attendance_hits(None, until, crm_only=True)


class DiscountRedeemed(ReversibleFirstRule):
    """``roo.event``: a fulfilled Roo event discount, not cancelled or failed since."""

    id = "events.discount_redeemed"
    badge = "roo.event"
    reason_code = "cancelled"

    def sources(self):
        from roo.models import EventDiscountRedemption

        return (Source("roo.eventdiscountredemption", lambda: EventDiscountRedemption,
                       lambda: EventDiscountRedemption.objects.filter(status="fulfilled", fulfilled_at__isnull=False),
                       ts="fulfilled_at", user="user_id"),)


class HackathonSubmissions(CountRule):
    """``hack.submit``: distinct hackathons with a submission (generic hackathons, Health Hack, eSafety)."""

    id = "events.hackathon_submissions"
    tiered_badge = "hack.submit"

    def sources(self):
        from django.db.models import CharField, Value
        from django.db.models.functions import Cast, Concat

        from esafety.models import Submission as EsafetySubmission
        from generic_hackathons.models import GenericHackathonSubmission
        from hospital.models import Submission as HospitalSubmission

        def unit(prefix, field):
            return Concat(Value(prefix), Cast(field, CharField()), output_field=CharField())

        return (
            Source("esafety.submission", lambda: EsafetySubmission,
                   lambda: EsafetySubmission.objects.annotate(hackathon_key=Value("esafety", output_field=CharField())),
                   ts="submitted_at", user="user_id", unit="hackathon_key"),
            Source("generic_hackathons.generichackathonsubmission", lambda: GenericHackathonSubmission,
                   lambda: GenericHackathonSubmission.objects.filter(user__isnull=False).annotate(
                       hackathon_key=unit("generic:", "hackathon_id")),
                   ts="created_at", user="user_id", unit="hackathon_key"),
            Source("hospital.submission", lambda: HospitalSubmission,
                   lambda: HospitalSubmission.objects.annotate(hackathon_key=unit("hospital:", "round_id")),
                   ts="submitted_at", user="user_id", unit="hackathon_key"),
        )


class Registered(FirstRule):
    """``event.rsvp`` (Auto+): a first approved, not removed, CRM event registration.

    The registration belongs to a CRM contact, so it counts only where the
    contact is linked to an account (``crm.Contact.user``) whose email is
    verified. A contact matched by email alone never counts. Not reversible.
    """

    id = "events.registered"
    version = 2
    badge = "event.rsvp"

    def sources(self):
        from crm.models import EventRegistration

        return (Source("crm.eventregistration", lambda: EventRegistration,
                       lambda: EventRegistration.objects.filter(
                           approval_status="approved", removed_at__isnull=True, registered_at__isnull=False,
                           contact__user__isnull=False, contact__user__email_verified_at__isnull=False,
                       ),
                       ts="registered_at", user="contact__user_id"),)

    def scan_live(self, *, after, until, limit):
        """Revisit registrations when approval, the signup or verified linkage changes."""
        from django.db.models import F, Window
        from django.db.models.functions import Greatest, RowNumber

        from .base import keyset, page

        source = self.sources()[0]
        eligible = source.query().filter(registered_at__lt=until).annotate(qualified_at=Greatest(
            "registered_at", "updated_at", "contact__updated_at", "contact__user__email_verified_at",
        ))
        rows = list(keyset(eligible, "qualified_at", after, until).values(
            "pk", source.user, "qualified_at",
        )[:limit + 1])
        rows, cursor, more = page(rows, limit, "qualified_at")
        users = {row[source.user] for row in rows}
        if not users:
            return [], cursor, more
        first = (eligible.filter(qualified_at__lt=until, contact__user_id__in=users).annotate(
            rank=Window(RowNumber(), partition_by=[F(source.user)],
                        order_by=[F(source.ts).asc(), F("pk").asc()]),
        ).filter(rank=1).order_by(source.user).values("pk", source.user, source.ts)[:len(users)])
        return [Hit(row[source.user], self.badge, None, row[source.ts],
                    f"{source.tag}:{row['pk']}", reason_for(self.badge)) for row in first], cursor, more


class HackathonTeam(FirstRule):
    """``hack.team`` (Auto+): first joined or led a hackathon team (generic hackathons and Health Hack).

    Team members have no join date, so B10a records one join row per
    (team, member) when they are added. Leading a generic team counts from the
    team's creation, which also covers teams from before join rows existed.
    Not reversible: leaving later keeps the badge.
    """

    id = "events.hackathon_team"
    badge = "hack.team"

    def sources(self):
        from generic_hackathons.models import GenericHackathonTeam, GenericHackathonTeamJoin
        from hospital.models import TeamJoin

        return (
            Source("generic_hackathons.generichackathonteam", lambda: GenericHackathonTeam,
                   lambda: GenericHackathonTeam.objects.filter(leader__isnull=False),
                   ts="created_at", user="leader_id"),
            Source("generic_hackathons.generichackathonteamjoin", lambda: GenericHackathonTeamJoin,
                   lambda: GenericHackathonTeamJoin.objects.all(), ts="joined_at", user="user_id"),
            Source("hospital.teamjoin", lambda: TeamJoin, lambda: TeamJoin.objects.all(),
                   ts="joined_at", user="user_id"),
        )


class HealthHackDiagnosis(FirstRule):
    """``hack.diagnosis`` (Auto+): a correct Health Hack sim diagnosis the member claimed while signed in.

    Only guesses bound to an account by the signed-in claim (``user`` set from
    the request, dated ``user_claimed_at``). The typed prize email is never
    matched. Not reversible.
    """

    id = "events.health_hack_diagnosis"
    badge = "hack.diagnosis"

    def sources(self):
        from hospital.models import SimDiagnosisGuess

        return (Source("hospital.simdiagnosisguess", lambda: SimDiagnosisGuess,
                       lambda: SimDiagnosisGuess.objects.filter(
                           is_correct=True, user__isnull=False, user_claimed_at__isnull=False,
                       ),
                       ts="user_claimed_at", user="user_id"),)


RULES = (FirstCheckin(), CheckedIn(), DiscountRedeemed(), HackathonSubmissions(), Registered(), HackathonTeam(),
         HealthHackDiagnosis())
