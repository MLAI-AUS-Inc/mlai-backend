"""Member-safe directory statistics from the ledger-backed ladder and completed sessions."""
from decimal import Decimal, ROUND_HALF_UP

from django.db.models import Avg, Case, Count, F, IntegerField, Q, Value, When
from django.utils import timezone

from community_chat.volunteer.access import community_id
from community_chat.volunteer.admin_rank_history import report_ranks
from community_chat.volunteer.models import VolunteerSourceReceipt
from community_chat.volunteer.profile_progression import (
    BADGE_ORIGIN, PROFILE_KIND, PROFILE_STATUS, profile_contributions_enabled, public_position,
)
from .models import MentorSession, MentorSessionFeedback

MIN_RATING_FOUNDERS = 3


def published_positions(user_ids):
    if not user_ids or not profile_contributions_enabled():
        return {}
    scope = community_id()
    published = list(VolunteerSourceReceipt.objects.filter(
        community=scope, origin=BADGE_ORIGIN, kind=PROFILE_KIND, status=PROFILE_STATUS,
        actor_id__in=user_ids,
    ).values_list('actor_id', flat=True).distinct())
    if not published:
        return {}
    # This is the existing, batched reconciliation for the same one-record ledger
    # used by published member profiles. Only current position is member-facing.
    now = timezone.now()
    return {uid: public_position(current) for uid, (current, _) in report_ranks(published, scope, now, now).items()}


def directory_statistics(profiles):
    users_by_profile = {profile.pk: profile.user_id for profile in profiles}
    positions = published_positions(list(users_by_profile.values()))
    faces = MentorSessionFeedback
    eligible = Q(feedback__role=faces.ROLE_FOUNDER, feedback__respondent_id=F('founder_id'),
                 feedback__suspect_scanner=False, feedback__rated_at__isnull=False,
                 feedback__rating__in=(faces.RATING_SAD, faces.RATING_NEUTRAL, faces.RATING_HAPPY))
    score = Case(When(feedback__rating=faces.RATING_SAD, then=Value(1)),
                 When(feedback__rating=faces.RATING_NEUTRAL, then=Value(2)),
                 When(feedback__rating=faces.RATING_HAPPY, then=Value(3)), output_field=IntegerField())
    rows = MentorSession.objects.filter(mentor_id__in=users_by_profile, status=MentorSession.STATUS_COMPLETED).order_by().values(
        'mentor_id').annotate(completed=Count('pk', distinct=True), rated=Count('feedback', filter=eligible),
                              raters=Count('feedback__respondent_id', distinct=True, filter=eligible),
                              average=Avg(score, filter=eligible))
    sessions = {row['mentor_id']: row for row in rows}
    result = {}
    for pid, uid in users_by_profile.items():
        pos, row = positions.get(uid), sessions.get(pid)
        rated, avg = 0, None
        if row and row['rated']:
            if row['raters'] >= MIN_RATING_FOUNDERS:
                rated = row['rated']
                avg = float(Decimal(str(row['average'])).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP))
            else:
                rated = None
        result[pid] = {
            'level': pos['level'] if pos else None, 'rank_name': pos['rank']['name'] if pos else None,
            'completed_sessions': row['completed'] if row else 0, 'rated_sessions': rated, 'rating_average': avg,
        }
    return result
