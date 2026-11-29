"""Mentoring rules (``mentoring.*``): mentor sessions, from both sides (01 §4.5, §4.6, §5).

A session "happened" only when it is completed and the founder's own
feedback on it has a real rating (sad, neutral or happy; never ``no_show`` or
blank) and is not a suspected link scanner. ``completed_at`` is set 24 hours
after the end time whether or not the session ran, so the rating is the proof
and the rules date a held session by ``rated_at``. A member who books their
own mentor profile never counts as a distinct mentee.
"""

from datetime import timedelta

from django.db.models import F, Q

from .base import (
    MELBOURNE, FirstRule, ReversibleCountRule, ReversibleFirstRule, ReversibleProgressRule, Source,
    threshold_crossings,
)

HELD_RATINGS = ("sad", "neutral", "happy")
GOOD_RATINGS = ("neutral", "happy")
SETTLE_DAYS = timedelta(days=7)
FEEDBACK_TAG = "mentoring.mentorsessionfeedback"
SESSION_TAG = "mentoring.mentorsession"
PER_FOUNDER_CAP = 3


def _feedback_model():
    from mentoring.models import MentorSessionFeedback

    return MentorSessionFeedback


def _session_model():
    from mentoring.models import MentorSession

    return MentorSession


def founder_feedback():
    """Rated founder feedback that is not a suspected scanner (any rating)."""
    return _feedback_model().objects.filter(
        role="founder", rated_at__isnull=False, suspect_scanner=False, respondent_id=F("session__founder_id"),
    )


def held_feedback(ratings=HELD_RATINGS):
    """Founder feedback proving a completed session happened, on a session with a distinct mentee."""
    return founder_feedback().filter(rating__in=ratings, session__status="completed").exclude(
        session__founder_id=F("session__mentor__user_id"),
    )


def held_by_mentor(**extra):
    return Source(FEEDBACK_TAG, _feedback_model, held_feedback, ts="rated_at", user="session__mentor__user_id", **extra)


def held_by_mentee(**extra):
    return Source(FEEDBACK_TAG, _feedback_model, held_feedback, ts="rated_at", user="session__founder_id", **extra)


class MentorFirstSession(ReversibleFirstRule):
    """``mentor.session``: the first held session the member mentored."""

    id = "mentoring.mentor_first_session"
    badge = "mentor.session"
    reason_code = "rating_changed"

    def sources(self):
        return (held_by_mentor(),)


class MentorRepeat(ReversibleProgressRule):
    """``mentor.repeat``: three distinct mentees over at least two months, with two good ratings.

    "Good" is ``happy`` or ``neutral``. Months are the Melbourne months of the
    ratings. The badge is dated by the rating that met the last condition.
    """

    id = "mentoring.mentor_repeat"
    version = 2
    badge_ids = ("mentor.repeat",)
    reason_code = "rating_changed"

    def sources(self):
        return (held_by_mentor(extra=("session__founder_id", "rating")),)

    def crossings(self, rows):
        mentees, months, good = set(), set(), 0
        for index, row in enumerate(rows):
            mentees.add(row["session__founder_id"])
            local = row["ts"].astimezone(MELBOURNE)
            months.add((local.year, local.month))
            good += row["rating"] in GOOD_RATINGS
            if len(mentees) >= 3 and len(months) >= 2 and good >= 2:
                return [(index, "mentor.repeat", None)]
        return []


class MenteeSessionAccepted(ReversibleFirstRule):
    """``mentee.booked``: the member's first accepted session, dated by the mentor's reply.

    Declined, expired and cancelled sessions never count; a session cancelled
    7 or more days after it was accepted keeps the badge.
    """

    id = "mentoring.mentee_session_accepted"
    badge = "mentee.booked"
    reason_code = "cancelled"

    def _accepted(self):
        return _session_model().objects.filter(
            status__in=("accepted", "completed"), responded_at__isnull=False,
        ).exclude(founder_id=F("mentor__user_id"))

    def sources(self):
        return (Source(SESSION_TAG, _session_model, self._accepted, ts="responded_at", user="founder_id"),)

    def keep_sources(self):
        settled = lambda: _session_model().objects.filter(  # noqa: E731 - a one-line queryset factory
            Q(status__in=("accepted", "completed")) | Q(status="cancelled", cancelled_at__gte=F("responded_at") + SETTLE_DAYS),
            responded_at__isnull=False,
        ).exclude(founder_id=F("mentor__user_id"))
        return (Source(SESSION_TAG, _session_model, settled, ts="responded_at", user="founder_id"),)


class MenteeSessionsHeld(ReversibleCountRule):
    """``mentee.done`` tiers 1 and 5: held sessions, by session."""

    id = "mentoring.mentee_sessions_held"
    tiered_badge = "mentee.done"
    reason_code = "rating_changed"

    def sources(self):
        return (held_by_mentee(unit="session_id"),)


class MenteeFeedbackGiven(FirstRule):
    """``mentee.feedback``: the member's first rated founder feedback (kept if the rating changes)."""

    id = "mentoring.mentee_feedback_given"
    badge = "mentee.feedback"

    def sources(self):
        return (Source(FEEDBACK_TAG, _feedback_model, founder_feedback, ts="rated_at", user="respondent_id"),)


class MenteeDistinctMentors(ReversibleCountRule):
    """``mentee.variety``: held sessions with three distinct mentors."""

    id = "mentoring.mentee_distinct_mentors"
    single = (("mentee.variety", 3),)
    reason_code = "rating_changed"

    def sources(self):
        return (held_by_mentee(unit="session__mentor_id"),)


class MentorApproved(FirstRule):
    """``mentor.approved``: an approved, not rejected mentor profile (pausing keeps it)."""

    id = "mentoring.mentor_approved"
    badge = "mentor.approved"

    def _model(self):
        from mentoring.models import MentorProfile

        return MentorProfile

    def sources(self):
        return (Source("mentoring.mentorprofile", self._model,
                       lambda: self._model().objects.filter(approved_at__isnull=False, rejected_at__isnull=True),
                       ts="approved_at", user="user_id"),)


class MentorCalendarConnected(ReversibleFirstRule):
    """``mentor.calendar``: an approved mentor's connected booking calendar.

    The connection has no disconnect time, so a connection that is no longer
    connected keeps the badge only when it was last changed 7 or more days
    after it was made.
    """

    id = "mentoring.mentor_calendar_connected"
    badge = "mentor.calendar"
    reason_code = "disconnected"

    def _model(self):
        from mentoring.calendar_models import MentorCalendarConnection

        return MentorCalendarConnection

    def _approved(self):
        return self._model().objects.filter(
            user__mentor_profile__approved_at__isnull=False, user__mentor_profile__rejected_at__isnull=True,
        )

    def sources(self):
        return (Source("mentoring.mentorcalendarconnection", self._model,
                       lambda: self._approved().filter(status="connected"), ts="created_at", user="user_id"),)

    def keep_sources(self):
        kept = lambda: self._approved().filter(  # noqa: E731 - a one-line queryset factory
            Q(status="connected") | Q(updated_at__gte=F("created_at") + SETTLE_DAYS))
        return (Source("mentoring.mentorcalendarconnection", self._model, kept, ts="created_at", user="user_id"),)


class MentorSessionsHeld(ReversibleProgressRule):
    """``mentor.many`` tiers 10, 25 and 50: held sessions mentored, at most three per founder."""

    id = "mentoring.mentor_sessions_held"
    version = 2
    badge_ids = ("mentor.many",)
    reason_code = "rating_changed"

    def sources(self):
        return (held_by_mentor(unit="session_id", extra=("session__founder_id",)),)

    def crossings(self, rows):
        from ..catalogue import tiers

        per_founder, sessions, values = {}, set(), []
        for row in rows:
            founder = row["session__founder_id"]
            counts = row["unit"] not in sessions and per_founder.get(founder, 0) < PER_FOUNDER_CAP
            if counts:
                sessions.add(row["unit"])
                per_founder[founder] = per_founder.get(founder, 0) + 1
            values.append(1 if counts else 0)
        return threshold_crossings(values, [("mentor.many", value, value) for value in tiers("mentor.many")])


class MentorHappyFounders(ReversibleCountRule):
    """``mentor.thanks`` tiers 5 and 20: distinct founders who rated a session Great (``happy``)."""

    id = "mentoring.mentor_happy_founders"
    tiered_badge = "mentor.thanks"
    reason_code = "rating_changed"

    def sources(self):
        return (Source(FEEDBACK_TAG, _feedback_model, lambda: held_feedback(("happy",)), ts="rated_at",
                       user="session__mentor__user_id", unit="session__founder_id"),)


RULES = (
    MentorFirstSession(), MentorRepeat(), MenteeSessionAccepted(), MenteeSessionsHeld(), MenteeFeedbackGiven(),
    MenteeDistinctMentors(), MentorApproved(), MentorCalendarConnected(), MentorSessionsHeld(),
    MentorHappyFounders(),
)
