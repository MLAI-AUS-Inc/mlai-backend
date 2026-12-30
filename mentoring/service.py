"""Business logic for Vibe Mentoring.

Patterns are copied from roo.meeting_rooms.MeetingRoomService: errors carry a
code, message and HTTP status; a request id makes creation idempotent; points
move in the same transaction as the session row; a Postgres advisory lock
serialises writers for one mentor.

Points flow (all via PointsService, source MANUAL, reference_type MENTOR_SESSION
so no roo migration is needed):
  request  -> nothing is charged (only an early balance check)
  accept   -> redeem an eligible Arcade pass or spend key mentor_charge:{id}
  cancel after accept, before the start time -> refund key mentor_release:{id}
  cancel at or after the start time -> refused (session_started), by either side
  decline / expiry / cancel before accept -> no points move
  complete -> award  key mentor_payout:{id}   mentor receives the price
Scheduled discovery and session reads both handle expiry and auto-completion.
"""

import hashlib
import logging
import re
import uuid
from datetime import date, datetime, time, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from community_chat import arcade_passes
from roo.models import PointsAccount
from roo.permissions import InsufficientBalanceError
from roo.services import PointsService

from . import google, scheduling
from .models import (
    hash_invite_token,
    mask_email,
    MENTOR_PRICE_OPTIONS,
    NEW_MENTOR_PRICE_ROO,
    NEW_MENTOR_SESSION_MINUTES,
    LOCATION_MLAI_SPACE,
    LOCATION_VIDEO,
    MAX_SESSION_MINUTES,
    MIN_SESSION_MINUTES,
    MentorAvailabilityRule,
    MentorInvite,
    MentorProfile,
    MentorSession,
)

logger = logging.getLogger(__name__)

LEDGER_SOURCE = 'MANUAL'
LEDGER_REFERENCE_TYPE = 'MENTOR_SESSION'
PAYOUT_ACTOR = 'MENTORING'
MAX_AVAILABILITY_WINDOWS = 28
MAX_AWAY_RANGES = 20
# A pending meeting claim older than this is stale (the process died) and may be reclaimed.
MEETING_CLAIM_TIMEOUT_SECONDS = 120
_TIME_RE = re.compile(r'^([01]\d|2[0-3]):([0-5]\d)$')
_EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')


class MentoringError(Exception):
    def __init__(self, code, message, status_code=409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def _ttl_hours():
    return int(getattr(settings, 'MENTOR_REQUEST_TTL_HOURS', 48))


def _auto_complete_hours():
    return int(getattr(settings, 'MENTOR_AUTO_COMPLETE_HOURS', 24))


def _advisory_key(text):
    digest = hashlib.blake2b(text.encode('utf-8'), digest_size=8).digest()
    return int.from_bytes(digest, byteorder='big', signed=True)


def _lock_keys(*texts):
    if connection.vendor != 'postgresql':
        return
    with connection.cursor() as cursor:
        for key in sorted({_advisory_key(t) for t in texts}):
            cursor.execute('SELECT pg_advisory_xact_lock(%s)', [key])


def _lock_users(*user_ids):
    """Use the canonical wallet User-before-account order across participant roles."""
    list(get_user_model().objects.select_for_update().filter(pk__in=set(user_ids)).order_by('pk'))


def _reserve_session(session):
    from .instant_booking import reserve_session
    reserve_session(session)


def _release_reservations(session):
    session.time_reservations.update(active=False)


def _display_name(user):
    return (user.full_name or '').strip() or 'MLAI member'


# ---------------------------------------------------------------- validation

def parse_aware_datetime(value):
    if not isinstance(value, str):
        raise MentoringError('invalid_time', 'starts_at must be an ISO 8601 time with an offset.', 400)
    parsed = parse_datetime(value)
    if parsed is None or parsed.tzinfo is None:
        raise MentoringError('invalid_time', 'starts_at must be an ISO 8601 time with an offset.', 400)
    return parsed.astimezone(dt_timezone.utc)


def parse_mentor_id(value):
    # bool is an int subclass: JSON true must not resolve to mentor 1.
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise MentoringError('invalid_mentor_id', 'mentor_id must be a whole number.', 400)
    return value


def parse_request_id(value):
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        raise MentoringError('invalid_request_id', 'client_request_id must be a UUID.', 400)


def _clean_text(value, field, max_length, required=False):
    if value is None:
        value = ''
    if not isinstance(value, str):
        raise MentoringError('invalid_field', f'{field} must be text.', 400)
    value = value.strip()
    if required and not value:
        raise MentoringError('invalid_field', f'{field} is required.', 400)
    if len(value) > max_length:
        raise MentoringError('invalid_field', f'{field} must be at most {max_length} characters.', 400)
    return value


def _clean_url(value, field):
    value = _clean_text(value, field, 500)
    if value and not re.match(r'^https://[^\s]+$', value):
        raise MentoringError('invalid_field', f'{field} must be an https link.', 400)
    return value


MAX_BRIEF_QUESTIONS = 8
MAX_QUESTION_TEXT = 200
MAX_ANSWER_LENGTH = 1000
_QUESTION_ID_RE = re.compile(r'^[a-z0-9_-]{1,40}$')

# The questions every mentor without a custom list gets. Ids double as the
# legacy brief keys, so old clients that send {stage, struggle, outcome, link}
# keep working.
DEFAULT_BRIEF_QUESTIONS = (
    {'id': 'stage', 'text': 'Where is your startup at?', 'required': True, 'max_length': 200},
    {'id': 'struggle', 'text': 'What is the hardest thing right now?', 'required': True, 'max_length': 1000},
    {'id': 'outcome', 'text': 'What would you like out of this session?', 'required': True, 'max_length': 1000},
    {'id': 'link', 'text': 'A link to share (optional)', 'required': False, 'max_length': 500, 'kind': 'link'},
)
_LEGACY_BRIEF_FIELDS = {
    'stage': 'brief_stage', 'struggle': 'brief_struggle',
    'outcome': 'brief_outcome', 'link': 'brief_link',
}


def effective_brief_questions(stored):
    """The mentor's questions, or the default four when none are set."""
    if not stored:
        return [dict(q) for q in DEFAULT_BRIEF_QUESTIONS]
    return [
        {'id': q['id'], 'text': q['text'], 'required': bool(q.get('required')),
         'max_length': MAX_ANSWER_LENGTH}
        for q in stored
    ]


def validate_brief_questions(value):
    """Validate a mentor's question list for storage. An empty list resets to defaults."""
    if not isinstance(value, list) or len(value) > MAX_BRIEF_QUESTIONS:
        raise MentoringError(
            'invalid_brief_questions',
            f'brief_questions must be a list of at most {MAX_BRIEF_QUESTIONS} questions.', 400,
        )
    out, seen = [], set()
    for item in value:
        if not isinstance(item, dict):
            raise MentoringError('invalid_brief_questions', 'Each question must be an object.', 400)
        text = _clean_text(item.get('text'), 'question', MAX_QUESTION_TEXT, required=True)
        required = item.get('required', True)
        if not isinstance(required, bool):
            raise MentoringError('invalid_brief_questions', 'required must be true or false.', 400)
        qid = item.get('id')
        if not isinstance(qid, str) or not _QUESTION_ID_RE.match(qid) or qid in seen:
            qid = uuid.uuid4().hex[:12]
        seen.add(qid)
        out.append({'id': qid, 'text': text, 'required': required})
    return out


def validate_brief(brief, questions=None):
    """Validate answers against the mentor's questions.

    Returns the model fields for a new session: the snapshot in brief_answers
    (question text copied in) and, for the default questions, the legacy fields.
    """
    if not isinstance(brief, dict):
        raise MentoringError('invalid_brief', 'A brief is required.', 400)
    custom = bool(questions)
    effective = effective_brief_questions(questions)
    raw_answers = brief.get('answers')
    if raw_answers is not None:
        if not isinstance(raw_answers, list):
            raise MentoringError('invalid_brief', 'answers must be a list.', 400)
        by_id = {}
        for item in raw_answers:
            if not isinstance(item, dict) or not isinstance(item.get('id'), str):
                raise MentoringError('invalid_brief', 'Each answer needs an id.', 400)
            by_id[item['id']] = item.get('answer')
    else:
        by_id = {q['id']: brief.get(q['id']) for q in effective}
    snapshot = []
    for q in effective:
        label = f"brief.{q['id']}" if not custom else f"answer to '{q['text']}'"
        if q.get('kind') == 'link':
            answer = _clean_url(by_id.get(q['id']), label)
        else:
            answer = _clean_text(by_id.get(q['id']), label, q['max_length'], required=q['required'])
        snapshot.append({'id': q['id'], 'question': q['text'], 'required': q['required'], 'answer': answer})
    fields = {'brief_answers': snapshot}
    for item in snapshot:
        if not custom and item['id'] in _LEGACY_BRIEF_FIELDS:
            fields[_LEGACY_BRIEF_FIELDS[item['id']]] = item['answer']
    return fields


def session_brief_answers(session):
    """Question and answer pairs for a session, old sessions included."""
    if getattr(session, "brief_answers", None):
        return [
            {'id': a['id'], 'question': a['question'], 'required': bool(a.get('required')), 'answer': a['answer']}
            for a in session.brief_answers
        ]
    return [
        {'id': q['id'], 'question': q['text'], 'required': q['required'],
         'answer': getattr(session, _LEGACY_BRIEF_FIELDS[q['id']])}
        for q in DEFAULT_BRIEF_QUESTIONS
    ]


def _parse_hhmm(value, field):
    match = _TIME_RE.match(value) if isinstance(value, str) else None
    if not match:
        raise MentoringError('invalid_availability', f'{field} must be HH:MM.', 400)
    return time(int(match.group(1)), int(match.group(2)))


def validate_availability(windows):
    if not isinstance(windows, list) or len(windows) > MAX_AVAILABILITY_WINDOWS:
        raise MentoringError(
            'invalid_availability',
            f'availability must be a list of at most {MAX_AVAILABILITY_WINDOWS} windows.', 400,
        )
    parsed = []
    for window in windows:
        if not isinstance(window, dict):
            raise MentoringError('invalid_availability', 'Each window must be an object.', 400)
        weekday = window.get('weekday')
        if isinstance(weekday, bool) or not isinstance(weekday, int) or not 0 <= weekday <= 6:
            raise MentoringError('invalid_availability', 'weekday must be 0 (Monday) to 6 (Sunday).', 400)
        start = _parse_hhmm(window.get('start'), 'start')
        end = _parse_hhmm(window.get('end'), 'end')
        if end <= start:
            raise MentoringError('invalid_availability', 'A window must end after it starts.', 400)
        parsed.append((weekday, start, end))
    parsed.sort()
    for earlier, later in zip(parsed, parsed[1:]):
        if earlier[0] == later[0] and later[1] < earlier[2]:
            raise MentoringError('invalid_availability', 'Availability windows must not overlap.', 400)
    return parsed


def validate_away_dates(value):
    """Return a clean, sorted list of {"from", "to"} ISO date strings (inclusive)."""
    if not isinstance(value, list) or len(value) > MAX_AWAY_RANGES:
        raise MentoringError('invalid_away_dates', f'away_dates must be a list of at most {MAX_AWAY_RANGES} ranges.', 400)
    clean = []
    for item in value:
        try:
            first = date.fromisoformat(item['from'])
            last = date.fromisoformat(item['to'])
        except (KeyError, TypeError, ValueError):
            raise MentoringError('invalid_away_dates', 'Each range needs from and to as YYYY-MM-DD.', 400)
        if last < first or (last - first).days > 366:
            raise MentoringError('invalid_away_dates', 'A range must end on or after it starts and last at most a year.', 400)
        clean.append((first, last))
    clean.sort()
    return [{'from': a.isoformat(), 'to': b.isoformat()} for a, b in clean]


def _away_ranges(profile):
    out = []
    for item in profile.away_dates or []:
        try:
            out.append((date.fromisoformat(item['from']), date.fromisoformat(item['to'])))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def validate_profile_update(payload, current):
    """Return a dict of validated fields. current is a dict of existing values."""
    if not isinstance(payload, dict):
        raise MentoringError('invalid_payload', 'A JSON object is required.', 400)
    clean = {}
    if 'headline' in payload:
        clean['headline'] = _clean_text(payload['headline'], 'headline', 140)
    if 'bio' in payload:
        clean['bio'] = _clean_text(payload['bio'], 'bio', 2000)
    if 'topics' in payload:
        topics = payload['topics']
        if not isinstance(topics, list) or len(topics) > 10:
            raise MentoringError('invalid_field', 'topics must be a list of at most 10 items.', 400)
        clean['topics'] = [_clean_text(t, 'topic', 40, required=True) for t in topics]
    if 'timezone' in payload:
        name = _clean_text(payload['timezone'], 'timezone', 64, required=True)
        try:
            ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            raise MentoringError('invalid_field', 'Unknown timezone.', 400)
        clean['timezone'] = name
    if 'away_dates' in payload:
        clean['away_dates'] = validate_away_dates(payload['away_dates'])
    if 'session_minutes' in payload:
        minutes = payload['session_minutes']
        if (
            isinstance(minutes, bool) or not isinstance(minutes, int)
            # An existing mentor can keep a saved length from before these limits.
            or (minutes != current.get('session_minutes')
                and (not MIN_SESSION_MINUTES <= minutes <= MAX_SESSION_MINUTES or minutes % 5))
        ):
            raise MentoringError(
                'invalid_field',
                f'Session length must be a multiple of 5 from {MIN_SESSION_MINUTES} to {MAX_SESSION_MINUTES} minutes.', 400,
            )
        clean['session_minutes'] = minutes
    if 'price_roo' in payload:
        price = payload['price_roo']
        if type(price) is not int or (price != current.get('price_roo') and price not in MENTOR_PRICE_OPTIONS):
            raise MentoringError('invalid_field', 'Choose a listed Roo price for the session.', 400)
        clean['price_roo'] = price
    if 'location_type' in payload:
        if payload['location_type'] not in (LOCATION_MLAI_SPACE, LOCATION_VIDEO):
            raise MentoringError('invalid_field', 'location_type must be mlai_space or video.', 400)
        clean['location_type'] = payload['location_type']
    if 'busy_calendar_email' in payload:
        email = _clean_text(payload['busy_calendar_email'], 'busy_calendar_email', 254).lower()
        if email and not _EMAIL_RE.match(email):
            raise MentoringError('invalid_field', 'busy_calendar_email must be an email address.', 400)
        clean['busy_calendar_email'] = email
    if 'space_notes' in payload:
        clean['space_notes'] = _clean_text(payload['space_notes'], 'space_notes', 300)
    if 'brief_questions' in payload:
        clean['brief_questions'] = validate_brief_questions(payload['brief_questions'])
    for field, minimum, maximum in (
        ('buffer_before_minutes', 0, 120), ('buffer_after_minutes', 0, 120),
        ('minimum_notice_minutes', 0, 10080), ('booking_horizon_days', 1, 90),
    ):
        if field in payload:
            value = payload[field]
            if type(value) is not int or not minimum <= value <= maximum:
                raise MentoringError('invalid_field', f'{field} must be a whole number from {minimum} to {maximum}.', 400)
            if field.startswith('buffer_') and value % 5:
                raise MentoringError('invalid_field', f'{field} must be a multiple of five minutes.', 400)
            clean[field] = value
    if 'start_increment_minutes' in payload:
        if type(payload['start_increment_minutes']) is not int or payload['start_increment_minutes'] not in (5, 10, 15, 20, 30, 60):
            raise MentoringError('invalid_field', 'Choose a supported start-time increment.', 400)
        clean['start_increment_minutes'] = payload['start_increment_minutes']
    if 'accepting_bookings' in payload:
        if type(payload['accepting_bookings']) is not bool:
            raise MentoringError('invalid_field', 'accepting_bookings must be true or false.', 400)
        clean['accepting_bookings'] = payload['accepting_bookings']
    if 'meeting_artifact_policy' in payload:
        from .meeting_policy import validate_policy
        clean['meeting_artifact_policy'] = validate_policy(payload['meeting_artifact_policy'])
    # Video capability is verified by personal calendar readiness for instant bookings.
    return clean


def _application_state(profile):
    if profile is None:
        return 'submitted'
    if profile.is_active:
        return 'approved'
    if getattr(profile, 'rejected_at', None):
        return 'declined'
    if getattr(profile, 'paused_at', None) or getattr(profile, 'approved_at', None):
        return 'paused'
    return 'submitted'


def _profile_changes(profile, payload):
    """Compare normalised values before deciding whether to contact Google."""
    clean = validate_profile_update(payload, {
        'location_type': profile.location_type, 'session_minutes': profile.session_minutes,
        'price_roo': profile.price_roo,
    })
    if clean.get('meeting_artifact_policy') and not profile.meeting_artifact_policy and payload.get('confirm_capture') is not True:
        raise MentoringError('capture_confirmation_required', 'Update Chat and explicitly enable automatic capture.', 409)
    if 'brief_questions' in clean and effective_brief_questions(clean['brief_questions']) == effective_brief_questions(profile.brief_questions):
        clean.pop('brief_questions')
    changes = {k: v for k, v in clean.items() if getattr(profile, k) != v}
    if 'availability' in payload:
        windows = validate_availability(payload['availability'])
        current = sorted((r.weekday, r.start_time, r.end_time) for r in profile.availability_rules.all())
        if windows != current:
            changes['availability'] = windows
    return changes


# ------------------------------------------------------------- serialisation

def serialize_mentor(profile, *, include_private=False):
    user = profile.user
    data = {
        'id': profile.pk,
        'name': _display_name(user),
        'avatar_url': getattr(user, 'avatar_url', None) or None,
        'headline': profile.headline,
        'bio': profile.bio or (getattr(user, 'about', '') or ''),
        'topics': list(profile.topics or []),
        'timezone': profile.timezone,
        'away_dates': list(profile.away_dates or []),
        'session_minutes': profile.session_minutes,
        'price_roo': profile.price_roo,
        'location_type': profile.location_type,
        'brief_questions': effective_brief_questions(profile.brief_questions),
        'accepting_bookings': getattr(profile, 'accepting_bookings', False),
        'buffer_before_minutes': getattr(profile, 'buffer_before_minutes', 15),
        'buffer_after_minutes': getattr(profile, 'buffer_after_minutes', 15),
        'minimum_notice_minutes': getattr(profile, 'minimum_notice_minutes', 240),
        'booking_horizon_days': getattr(profile, 'booking_horizon_days', 30),
        'start_increment_minutes': getattr(profile, 'start_increment_minutes', 15),
        'booking_revision': getattr(profile, 'booking_revision', 1),
        'meeting_artifact_policy': getattr(profile, 'meeting_artifact_policy', {}),
        'booking_mode': getattr(profile, 'booking_mode', 'legacy_request'),
    }
    if include_private:
        data.update({
            'is_active': profile.is_active,
            'application_state': _application_state(profile),
            'profile_version': profile.updated_at.isoformat() if getattr(profile, 'updated_at', None) else None,
            'busy_calendar_email': profile.busy_calendar_email,
            'space_notes': profile.space_notes,
        })
    return data


def _is_stale_pending(session, now=None):
    """A pending accepted session whose claim is missing or too old: the attempt died."""
    if session.status != MentorSession.STATUS_ACCEPTED or session.meeting_status != MentorSession.MEETING_PENDING:
        return False
    claimed = session.meeting_claimed_at
    stale_before = (now or timezone.now()) - timedelta(seconds=MEETING_CLAIM_TIMEOUT_SECONDS)
    return claimed is None or claimed <= stale_before


def _payout_details(session):
    # Only the hosting member gets a receipt. A completed status alone is
    # insufficient evidence of a posted credit, particularly for legacy rows.
    if session.price_roo <= 0:
        return {}
    if session.status == MentorSession.STATUS_ACCEPTED:
        return {'payout_status': 'pending', 'auto_complete_hours': _auto_complete_hours()}
    if session.status != MentorSession.STATUS_COMPLETED:
        return {}
    entry = session.payout_ledger_entry
    credited = (
        entry is not None and entry.user_id == session.mentor.user_id
        and entry.idempotency_key == f'mentor_payout:{session.pk}'
        and entry.kind == 'EARN' and entry.source == LEDGER_SOURCE
        and entry.reference_type == LEDGER_REFERENCE_TYPE and entry.reference_id == str(session.pk)
        and entry.delta_microroo == PointsService.roo_to_microroo(session.price_roo)
    )
    return {'payout_status': 'credited' if credited else 'unverified'}


def serialize_session(session, viewer):
    from .calendar_sync import public_status
    is_mentor = session.mentor.user_id == viewer.pk
    after_acceptance = session.status in (
        MentorSession.STATUS_ACCEPTED, MentorSession.STATUS_COMPLETED,
    )
    show_location = is_mentor or after_acceptance
    is_video = session.location_type == LOCATION_VIDEO
    return {
        'id': str(session.pk),
        'role': 'mentor' if is_mentor else 'founder',
        'status': session.status,
        'starts_at': session.starts_at.isoformat(),
        'ends_at': session.ends_at.isoformat(),
        'expires_at': session.expires_at.isoformat(),
        'price_roo': session.price_roo,
        'arcade_pass': not is_mentor and _uses_arcade_pass(session),
        **(_payout_details(session) if is_mentor else {}),
        'location_type': session.location_type,
        'location_detail': session.location_detail if show_location else '',
        # Only the two participants ever load a session, and the link is shown
        # only once the session is accepted (or completed).
        'meet_link': (session.meet_link or '') if (is_video and after_acceptance) else '',
        # A stale pending claim is shown as failed so the mentor is offered Retry (read only, no write).
        'meeting_status': (
            ('failed' if _is_stale_pending(session) else session.meeting_status)
            if (is_video and after_acceptance) else None
        ),
        'mentor': {
            'id': session.mentor_id,
            'name': _display_name(session.mentor.user),
            'avatar_url': getattr(session.mentor.user, 'avatar_url', None) or None,
        },
        'founder': {
            'name': _display_name(session.founder),
            'avatar_url': getattr(session.founder, 'avatar_url', None) or None,
        },
        'brief': {
            'stage': session.brief_stage,
            'struggle': session.brief_struggle,
            'outcome': session.brief_outcome,
            'link': session.brief_link,
        },
        'brief_answers': session_brief_answers(session),
        'booking_mode': getattr(session, 'booking_mode', 'legacy_request'),
        'capture_enabled': bool(getattr(session, 'meeting_provisioning', {}).get('verified')),
        'calendar_sync': public_status(session),
        'requested_at': session.requested_at.isoformat(),
        'responded_at': session.responded_at.isoformat() if session.responded_at else None,
        # The founder's own post-session rating; a mentor never sees it.
        'my_feedback': None if is_mentor else _my_feedback(session, viewer),
        'can_rate': (not is_mentor) and after_acceptance and _feedback_open(session),
    }


def _feedback_open(session):
    from .feedback import enabled
    return bool(enabled() and timezone.now() >= session.ends_at)


def _my_feedback(session, viewer):
    from .feedback import serialize_mine
    try:
        rows = session.feedback.all()
    except Exception:
        return None
    for row in rows:
        if row.respondent_id == viewer.pk:
            return serialize_mine(row)
    return None


# ------------------------------------------------------------------- points

def _uses_arcade_pass(session):
    return getattr(session, 'booking_snapshot', {}).get('arcade_pass') is True


def _pass_unavailable():
    return MentoringError(
        'arcade_pass_unavailable',
        'The free session is no longer available. Please review the booking again.', 409,
    )


def _refund_charge(session, *, actor_slack_id):
    """Refund the founder if (and only if) they were charged. Idempotent by key."""
    if session.charge_ledger_entry_id is None:
        if _uses_arcade_pass(session) and session.status in (
            MentorSession.STATUS_PROVISIONING, MentorSession.STATUS_ACCEPTED,
        ):
            arcade_passes.restore(session.founder, 'mentorship', str(session.pk))
        return
    ledger, _ = PointsService.refund(
        user=session.founder,
        delta=session.price_roo,
        source=LEDGER_SOURCE,
        description=f'Refund for mentor session {session.pk}',
        created_by_slack_id=actor_slack_id or '',
        idempotency_key=f'mentor_release:{session.pk}',
        reference_type=LEDGER_REFERENCE_TYPE,
        reference_id=str(session.pk),
        purchased_delta_microroo=session.purchased_points_cost_microroo,
        reverse_lifetime_spent=True,
    )
    session.release_ledger_entry = ledger


def _charge_founder(session):
    """Spend the price snapshot from the founder when the mentor accepts."""
    if session.price_roo <= 0:
        # Free session: nothing to charge, and spend() refuses a zero delta.
        return
    _lock_users(session.founder_id)
    if arcade_passes.redeem(session.founder, 'mentorship', session.price_roo, str(session.pk)):
        session.booking_snapshot = {**session.booking_snapshot, 'arcade_pass': True}
        return
    # Never silently spend Roo when a quote or request promised a free session.
    if _uses_arcade_pass(session):
        raise _pass_unavailable()
    account = PointsAccount.objects.select_for_update().filter(user=session.founder).first()
    if account is not None:
        PointsService._ensure_microroo_account(account)
    price_microroo = PointsService.roo_to_microroo(session.price_roo)
    purchased = min(account.purchased_topup_balance_microroo if account else 0, price_microroo)
    try:
        ledger, _ = PointsService.spend(
            user=session.founder, delta=session.price_roo, source=LEDGER_SOURCE,
            description=f'Mentor session {session.pk} with mentor {session.mentor_id}',
            created_by_slack_id=session.founder.slack_id or '',
            idempotency_key=f'mentor_charge:{session.pk}',
            reference_type=LEDGER_REFERENCE_TYPE, reference_id=str(session.pk),
            purchased_delta_microroo=purchased,
        )
    except InsufficientBalanceError:
        raise MentoringError(
            'founder_insufficient_points',
            'The founder no longer has enough Roo Points. The request stays open.', 409,
        )
    session.charge_ledger_entry = ledger
    session.purchased_points_cost_microroo = purchased


def _pay_mentor(session):
    # A free session (price 0) has nothing to pay. PointsService.award refuses a
    # zero delta, and raising here made every scheduler tick fail on the same
    # due session, so settle it without a ledger row.
    if session.price_roo <= 0:
        return
    ledger, _ = PointsService.award(
        user=session.mentor.user,
        delta=session.price_roo,
        source=LEDGER_SOURCE,
        description=f'Mentor session {session.pk} completed',
        # A fixed label, not the mentor's Slack id: the weekly points-admin
        # allowance sums EARN rows by this field, and a payout is not a manual award.
        created_by_slack_id=PAYOUT_ACTOR,
        idempotency_key=f'mentor_payout:{session.pk}',
        reference_type=LEDGER_REFERENCE_TYPE,
        reference_id=str(session.pk),
    )
    session.payout_ledger_entry = ledger


def _due_filter(now):
    """Exclude calendar holds before slicing either bounded settlement queue."""
    from .calendar_sync import settlement_candidates
    return (
        Q(status=MentorSession.STATUS_REQUESTED, expires_at__lte=now)
        | (Q(status=MentorSession.STATUS_ACCEPTED, ends_at__lte=now - timedelta(hours=_auto_complete_hours()))
           & settlement_candidates(now))
    )


# ------------------------------------------------------------------- service

class MentoringService:
    # ---- reads

    @staticmethod
    def directory_profiles():
        return MentorProfile.objects.filter(is_active=True).order_by('user__first_name', 'user__last_name', 'pk')[:100]

    @staticmethod
    def list_mentors(viewer):
        from .directory_stats import directory_statistics
        profiles = list(MentoringService.directory_profiles().select_related('user'))
        stats = directory_statistics(profiles)
        # Read the viewer's unused passes once for the entire directory.
        has_pass = 'mentorship' in arcade_passes.counts(viewer)
        return [
            {
                **serialize_mentor(p), **stats[p.pk], 'is_me': p.user_id == viewer.pk,
                'arcade_pass': has_pass and p.user_id != viewer.pk and arcade_passes.eligible('mentorship', p.price_roo),
            }
            for p in profiles
        ]

    @staticmethod
    def _get_active_mentor(mentor_id):
        try:
            return MentorProfile.objects.select_related('user').get(pk=mentor_id, is_active=True)
        except (MentorProfile.DoesNotExist, ValueError, TypeError):
            raise MentoringError('mentor_not_found', 'Mentor not found.', 404)

    @classmethod
    def free_slots(cls, mentor, first_day, last_day, now=None, settle_first=True):
        """Free slots from weekly rules and bookings only (no Google call)."""
        return cls._free_slots(mentor, first_day, last_day, now, settle_first, with_google=False)[0]

    @classmethod
    def _google_busy(cls, mentor, first_day, last_day):
        """Return (busy intervals, busy_check) where busy_check is ok, failed or off."""
        from . import conflicts
        from .calendars.errors import CalendarError
        start, end = conflicts.window(mentor, first_day, last_day)
        try:
            return conflicts.read(mentor, start, end), 'ok'
        except (CalendarError, google.GoogleError) as exc:
            logger.warning('Mentor calendar unavailable: mentor=%s code=%s', mentor.pk, exc.code)
            return [], 'failed'

    @classmethod
    def _free_slots(cls, mentor, first_day, last_day, now=None, settle_first=True, with_google=False, external_busy=None):
        now = now or timezone.now()
        problem = scheduling.validate_range(first_day, last_day)
        if problem:
            raise MentoringError('invalid_range', problem, 400)
        if settle_first:
            cls.sweep(mentor=mentor)
        rules = [
            (r.weekday, r.start_time, r.end_time)
            for r in mentor.availability_rules.all()
        ]
        busy_check = 'off'
        if external_busy is not None:
            busy_check = 'ok'
        elif with_google:
            google_busy, busy_check = cls._google_busy(mentor, first_day, last_day)
            if busy_check != 'ok':
                return [], busy_check
        if with_google or external_busy is not None:
            from .instant_booking import available_slots
            return available_slots(mentor, first_day, last_day, external_busy=(external_busy if external_busy is not None else google_busy), now=now), busy_check
        busy = list(MentorSession.objects.filter(
            mentor=mentor, status__in=MentorSession.ACTIVE_STATUSES, ends_at__gt=now,
        ).values_list('starts_at', 'ends_at'))
        slots = scheduling.generate_slots(
            rules=rules, tz_name=mentor.timezone, session_minutes=mentor.session_minutes,
            first_day=first_day, last_day=last_day, busy=busy, now=now,
            away=_away_ranges(mentor),
        )
        return slots, busy_check

    @classmethod
    def availability(cls, mentor_id, first_day=None, last_day=None):
        mentor = cls._get_active_mentor(mentor_id)
        now = timezone.now()
        tz = ZoneInfo(mentor.timezone)
        first_day = first_day or now.astimezone(tz).date()
        last_day = last_day or first_day + timedelta(days=13)
        problem = scheduling.validate_range(first_day, last_day)
        if problem:
            raise MentoringError('invalid_range', problem, 400)
        from .calendars.errors import CalendarError
        if getattr(mentor, 'booking_mode', 'legacy_request') == 'instant':
            from . import instant_booking
            try:
                slots = instant_booking.availability(mentor, first_day, last_day)
                busy_check = 'ok'
            except (CalendarError, MentoringError) as exc:
                logger.warning('Instant calendar unavailable: mentor=%s code=%s', mentor.pk, getattr(exc, 'code', 'calendar_unavailable'))
                slots, busy_check = [], 'failed'
        else:
            slots, busy_check = cls._free_slots(mentor, first_day, last_day, now=now, with_google=True)
        return {
            'mentor_id': mentor.pk,
            'timezone': mentor.timezone,
            'session_minutes': mentor.session_minutes,
            'price_roo': mentor.price_roo,
            'busy_check': busy_check,
            'availability_status': 'verified' if busy_check == 'ok' else 'temporarily_unavailable',
            'booking_mode': getattr(mentor, 'booking_mode', 'legacy_request'),
            'slots': [s.isoformat() for s in slots],
        }

    @classmethod
    def list_sessions(cls, user, role, status=None):
        cls.sweep(user=user)
        query = MentorSession.objects.select_related(
            'mentor__user', 'founder', 'payout_ledger_entry',
        ).prefetch_related('feedback')
        query = query.exclude(status=MentorSession.STATUS_PROVISIONING)
        if role == 'all':
            query = query.filter(Q(founder=user) | Q(mentor__user=user))
        elif role == 'mentor':
            query = query.filter(mentor__user=user)
        else:
            query = query.filter(founder=user)
        if status:
            query = query.filter(status=status)
        return [serialize_session(s, user) for s in query.order_by('-starts_at')[:200]]

    # ---- lazy settlement

    @classmethod
    def sweep(cls, *, user=None, mentor=None):
        """Expire or auto-complete due sessions for a user or mentor."""
        now = timezone.now()
        query = MentorSession.objects.all()
        if mentor is not None:
            query = query.filter(mentor=mentor)
        if user is not None:
            query = query.filter(Q(founder=user) | Q(mentor__user=user))
        due = query.filter(
            _due_filter(now)
        ).values_list('pk', flat=True)
        for pk in list(due[:50]):
            try:
                cls.settle(pk)
            except Exception:
                # A failed settlement must not break a read; it retries next time.
                logger.exception('mentor session settlement failed for %s', pk)

    @classmethod
    def settle(cls, session_id):
        initial = MentorSession.objects.select_related('mentor').get(pk=session_id)
        with transaction.atomic():
            _lock_users(initial.founder_id, initial.mentor.user_id)
            session = (
                MentorSession.objects.select_for_update()
                .select_related('mentor__user', 'founder').get(pk=session_id)
            )
            return cls._apply_settlement(session)

    @classmethod
    def _apply_settlement(cls, session):
        now = timezone.now()
        action = scheduling.settlement_action(
            status=session.status, now=now, starts_at=session.starts_at,
            ends_at=session.ends_at, expires_at=session.expires_at,
            auto_complete_hours=_auto_complete_hours(),
        )
        if action == 'expire':
            session.status = MentorSession.STATUS_EXPIRED
            session.responded_at = now
            session.save()
            _release_reservations(session)
        elif action == 'complete':
            from .calendar_sync import settlement_ready
            if not settlement_ready(session):
                return session
            _pay_mentor(session)
            session.status = MentorSession.STATUS_COMPLETED
            session.completed_at = now
            session.save()
            _release_reservations(session)
        return session

    # ---- profile

    @staticmethod
    def get_profile(user):
        try:
            profile = MentorProfile.objects.select_related('user').get(user=user)
        except MentorProfile.DoesNotExist:
            raise MentoringError('not_a_mentor', 'Your account is not set up as a mentor.', 404)
        from .directory_stats import directory_statistics
        data = {**serialize_mentor(profile, include_private=True), **directory_statistics([profile])[profile.pk],
                'price_options_roo': list(MENTOR_PRICE_OPTIONS)}
        from . import introduction_service
        if profile.is_active and introduction_service.enabled(user, owner=True):
            data['introductions_enabled'] = True
        data['availability'] = [
            {'weekday': r.weekday, 'start': r.start_time.strftime('%H:%M'), 'end': r.end_time.strftime('%H:%M')}
            for r in profile.availability_rules.all()
        ]
        return data

    @classmethod
    def update_profile(cls, user, payload):
        if not isinstance(payload, dict):
            raise MentoringError('invalid_payload', 'A JSON object is required.', 400)
        scheduling_fields = {'busy_calendar_email', 'space_notes', 'accepting_bookings', 'meeting_artifact_policy', 'session_minutes', 'price_roo', 'availability', 'timezone', 'away_dates', 'location_type', 'brief_questions', 'buffer_before_minutes', 'buffer_after_minutes', 'minimum_notice_minutes', 'booking_horizon_days', 'start_increment_minutes'}
        preflight_target = None
        preflight_revision = None
        # Permission and fresh-provider validation use a candidate copy OUTSIDE
        # the row-locking transaction; a location edit is validated as its new value.
        initial = MentorProfile.objects.select_related('user').filter(user=user).first()
        if initial is None:
            raise MentoringError('not_a_mentor', 'Your account is not set up as a mentor.', 404)
        clean_initial = _profile_changes(initial, payload)
        booking_change = bool(scheduling_fields.intersection(clean_initial))
        initial_version = initial.updated_at
        will_accept = clean_initial.get('accepting_bookings', initial.accepting_bookings)
        instant_write = clean_initial.get('accepting_bookings') is True or (
            initial.booking_mode == 'instant' and booking_change)
        if instant_write and type(payload.get('booking_revision')) is not int:
            raise MentoringError('upgrade_required', 'Open the updated settings page before changing booking settings.', 409)
        if will_accept and instant_write:
            from .instant_booking import enabled
            from .calendars.service import calendar_target, fetch_busy
            if not enabled():
                raise MentoringError('instant_booking_disabled', 'Instant booking is not available yet.', 409)
            if not initial.is_active:
                raise MentoringError('mentor_inactive', 'An admin must activate your mentor profile first.', 403)
            preflight_revision = initial.booking_revision
            # Detached in-memory model object: no writes occur before locking.
            for field, value in clean_initial.items():
                if field != 'availability':
                    setattr(initial, field, value)
            preflight_target = calendar_target(initial, verify=True)
            fetch_busy(initial, timezone.now(), timezone.now() + timedelta(days=1))
        with transaction.atomic():
            _lock_users(user.pk)
            try:
                profile = MentorProfile.objects.select_for_update(of=('self',)).select_related('user').get(user=user)
            except MentorProfile.DoesNotExist:
                raise MentoringError('not_a_mentor', 'Your account is not set up as a mentor.', 404)
            if not profile.is_active:
                raise MentoringError('mentor_inactive', 'An admin must activate your mentor profile first.', 403)
            if 'booking_revision' in payload and (type(payload['booking_revision']) is not int or payload['booking_revision'] != profile.booking_revision):
                raise MentoringError('settings_changed', 'Your settings changed. Refresh before saving.', 409)
            if profile.updated_at != initial_version or (
                'profile_version' in payload and payload['profile_version'] != profile.updated_at.isoformat()
            ):
                raise MentoringError('settings_changed', 'Your profile changed. Refresh before saving.', 409)
            if preflight_target is not None:
                from .calendars.service import calendar_target
                candidate = MentorProfile.objects.get(pk=profile.pk)
                for field, value in clean_initial.items():
                    if field != 'availability':
                        setattr(candidate, field, value)
                if profile.booking_revision != preflight_revision or calendar_target(candidate, verify=False) != preflight_target:
                    raise MentoringError('settings_changed', 'Calendar settings changed. Refresh before saving.', 409)
            clean = _profile_changes(profile, payload)
            if clean != clean_initial:
                raise MentoringError('settings_changed', 'Your settings changed. Refresh before saving.', 409)
            windows = clean.pop('availability', None)
            for field, value in clean.items():
                setattr(profile, field, value)
            if will_accept and booking_change:
                if not (windows if windows is not None else list(profile.availability_rules.all())):
                    raise MentoringError('availability_required', 'Add weekly availability before accepting bookings.', 409)
                profile.booking_mode = 'instant'
            if booking_change:
                profile.booking_revision += 1
            if clean or booking_change:
                profile.save()
            if windows is not None:
                profile.availability_rules.all().delete()
                MentorAvailabilityRule.objects.bulk_create([
                    MentorAvailabilityRule(mentor=profile, weekday=w, start_time=s, end_time=e)
                    for w, s, e in windows
                ])
        return cls.get_profile(user)

    # ---- invite-only mentor application

    @staticmethod
    def _load_invite(token, user, *, lock=False):
        """The invite for this token, or a MentoringError. Never consumes it.

        An invite made for an email address (no account yet) belongs to whoever
        signs in with that address: the first time its owner opens it, it is bound
        to their account. Anyone else is told which address to sign in with,
        masked.
        """
        if not isinstance(token, str) or not 20 <= len(token) <= 200:
            raise MentoringError('invite_invalid', 'This invite link is not valid.', 404)
        query = MentorInvite.objects.select_for_update() if lock else MentorInvite.objects
        try:
            invite = query.get(token_hash=hash_invite_token(token))
        except MentorInvite.DoesNotExist:
            raise MentoringError('invite_invalid', 'This invite link is not valid.', 404)
        if invite.user_id is None and invite.revoked_at is None and getattr(invite, 'email', ''):
            owner = get_user_model().objects.resolve_email(invite.email)
            if owner is not None and owner.pk == user.pk:
                with transaction.atomic():
                    # Bind once, under the row lock, so two tabs cannot race.
                    MentorInvite.objects.select_for_update().filter(pk=invite.pk, user__isnull=True).update(user=user)
                invite.user_id = user.pk
        if invite.user_id != user.pk:
            hint = mask_email(getattr(invite, 'email', ''))
            raise MentoringError(
                'invite_wrong_user',
                f'This invite was sent to {hint}. Sign in with that email address.' if hint
                else 'This invite was sent to a different account. Sign in as the invited person.', 403,
            )
        if invite.revoked_at is not None:
            raise MentoringError('invite_revoked', 'This invite is no longer valid.', 410)
        return invite

    @classmethod
    def check_invite(cls, user, token):
        """State of an invite for its own user: ready, submitted or approved."""
        invite = cls._load_invite(token, user)
        profile = MentorProfile.objects.filter(user=user).first()
        if invite.used_at is not None:
            state = _application_state(profile)
            return {'state': state, 'expires_at': invite.expires_at.isoformat()}
        if invite.expires_at <= timezone.now():
            raise MentoringError('invite_expired', 'This invite has expired. Ask MLAI for a new one.', 410)
        if profile is not None and profile.is_active:
            return {'state': 'approved', 'expires_at': invite.expires_at.isoformat()}
        return {
            'state': 'ready',
            'expires_at': invite.expires_at.isoformat(),
            'default_price_roo': NEW_MENTOR_PRICE_ROO, 'price_options_roo': list(MENTOR_PRICE_OPTIONS),
            'default_session_minutes': NEW_MENTOR_SESSION_MINUTES,
        }

    @classmethod
    def submit_application(cls, user, payload):
        """Create or update the user's profile as pending (is_active False)."""
        token = payload.get('token') if isinstance(payload, dict) else None
        with transaction.atomic():
            invite = cls._load_invite(token, user, lock=True)
            if invite.used_at is not None:
                raise MentoringError('invite_used', 'This invite has already been used.', 409)
            now = timezone.now()
            if invite.expires_at <= now:
                raise MentoringError('invite_expired', 'This invite has expired. Ask MLAI for a new one.', 410)
            profile = MentorProfile.objects.select_for_update().filter(user=user).first()
            if profile is not None and profile.is_active:
                raise MentoringError('already_a_mentor', 'You are already an active mentor.', 409)
            fields = {k: v for k, v in payload.items() if k not in ('token', 'away_dates', 'is_active', 'accepting_bookings', 'booking_revision')}
            fields.setdefault('price_roo', profile.price_roo if profile else NEW_MENTOR_PRICE_ROO)
            fields.setdefault('session_minutes', NEW_MENTOR_SESSION_MINUTES)
            clean = validate_profile_update(fields, {'price_roo': profile.price_roo} if profile else {})
            windows = validate_availability(fields.get('availability'))
            for name in ('headline', 'bio', 'topics', 'session_minutes', 'location_type'):
                if not clean.get(name):
                    raise MentoringError('invalid_field', f'{name} is required.', 400)
            if not windows:
                raise MentoringError('invalid_field', 'Add at least one weekly availability window.', 400)
            if profile is None:
                profile = MentorProfile(user=user)
            for field, value in clean.items():
                setattr(profile, field, value)
            profile.is_active = False  # staff approve in the Mentoring admin screen
            # A new application starts a fresh review.
            profile.approved_at = profile.rejected_at = profile.paused_at = None
            profile.reviewed_by = None
            profile.save()
            profile.availability_rules.all().delete()
            MentorAvailabilityRule.objects.bulk_create([
                MentorAvailabilityRule(mentor=profile, weekday=w, start_time=st, end_time=en)
                for w, st, en in windows
            ])
            invite.used_at = now
            invite.save(update_fields=['used_at'])
        return {'state': 'submitted'}

    # ---- request

    @staticmethod
    def _location(mentor):
        """The mentor sets one location; the founder does not choose."""
        # Video sessions get an automatic Meet link on accept, so no detail here.
        detail = '' if mentor.location_type == LOCATION_VIDEO else mentor.space_notes
        return mentor.location_type, detail

    @classmethod
    def request_session(cls, *, founder, mentor_id, starts_at, brief,
                        client_request_id, expected_price=None, require_arcade_pass=False):
        mentor_id = parse_mentor_id(mentor_id)
        starts_at = parse_aware_datetime(starts_at)
        request_id = parse_request_id(client_request_id)
        if not isinstance(require_arcade_pass, bool):
            raise MentoringError('invalid_field', 'require_arcade_pass must be a boolean.', 400)
        if isinstance(expected_price, bool) or not isinstance(expected_price, int):
            raise MentoringError(
                'expected_price_required',
                'expected_price (the whole-number price you were shown) is required.', 400,
            )
        if not isinstance(brief, dict):
            raise MentoringError('invalid_brief', 'A brief is required.', 400)
        # A retry of an already created request is answered from the stored
        # session, even if the mentor was deactivated or the price changed since.
        previous = (
            MentorSession.objects.select_related('mentor__user', 'founder')
            .filter(founder=founder, client_request_id=request_id).first()
        )
        if previous:
            return cls._replay(previous, mentor_id, starts_at), False
        mentor = cls._get_active_mentor(mentor_id)
        if getattr(mentor, 'booking_mode', 'legacy_request') == 'instant':
            raise MentoringError('upgrade_required', 'Open the updated booking page to book this mentor instantly.', 409)
        if mentor.user_id == founder.pk:
            raise MentoringError('own_mentor_profile', 'You cannot book yourself.', 409)
        cls.sweep(mentor=mentor)
        from . import conflicts
        check = conflicts.preflight(mentor, starts_at - timedelta(minutes=mentor.buffer_before_minutes),
            starts_at + timedelta(minutes=mentor.session_minutes + mentor.buffer_after_minutes))
        now = timezone.now()
        try:
            with transaction.atomic():
                _lock_users(founder.pk, mentor.user_id)
                _lock_keys(
                    f'mentoring:principal:{founder.pk}', f'mentoring:principal:{mentor.user_id}',
                    f'mentoring:mentor:{mentor.pk}', f'mentoring:founder:{founder.pk}',
                    f'mentoring:request:{request_id}',
                )
                existing = (
                    MentorSession.objects.select_for_update()
                    .select_related('mentor__user', 'founder')
                    .filter(founder=founder, client_request_id=request_id).first()
                )
                if existing:
                    return cls._replay(existing, mentor.pk, starts_at), False
                mentor = MentorProfile.objects.select_for_update().select_related('user').get(pk=mentor.pk)
                if not mentor.is_active:
                    raise MentoringError('mentor_not_found', 'Mentor not found.', 404)
                if mentor.booking_mode != 'legacy_request':
                    raise MentoringError('upgrade_required', 'Open the updated booking page.', 409)
                conflicts.validate(mentor, check)
                if expected_price != mentor.price_roo:
                    raise MentoringError('price_changed', 'The price has changed. Please review it.', 400)
                brief_fields = validate_brief(brief, mentor.brief_questions)
                chosen, detail = cls._location(mentor)
                ends_at = starts_at + timedelta(minutes=mentor.session_minutes)
                day = starts_at.astimezone(ZoneInfo(mentor.timezone)).date()
                slots = cls._free_slots(mentor, day, day, now=now, settle_first=False, external_busy=check['busy'])[0]
                if starts_at not in slots:
                    raise MentoringError('slot_unavailable', 'That time is no longer available.', 409)
                if MentorSession.objects.filter(
                    founder=founder, status__in=MentorSession.ACTIVE_STATUSES,
                    starts_at__lt=ends_at, ends_at__gt=starts_at,
                ).exists():
                    raise MentoringError('founder_busy', 'You already have a mentor session at that time.', 409)

                # Nothing is charged now; this only fails early for a founder who
                # clearly cannot pay. The charge happens when the mentor accepts.
                has_pass = arcade_passes.available(founder, 'mentorship', mentor.price_roo)
                if require_arcade_pass and not has_pass:
                    raise _pass_unavailable()
                if not has_pass and PointsService.get_available_microroo(founder) < PointsService.roo_to_microroo(mentor.price_roo):
                    raise InsufficientBalanceError('not enough points')
                session = MentorSession(
                    mentor=mentor, founder=founder, starts_at=starts_at, ends_at=ends_at,
                    price_roo=mentor.price_roo,
                    booking_snapshot={'arcade_pass': True} if has_pass else {},
                    location_type=chosen, location_detail=detail,
                    buffer_before_minutes=mentor.buffer_before_minutes,
                    buffer_after_minutes=mentor.buffer_after_minutes,
                    client_request_id=request_id, requested_at=now,
                    expires_at=scheduling.request_expiry(now=now, starts_at=starts_at, ttl_hours=_ttl_hours()),
                    **brief_fields,
                )
                session.save()
                _reserve_session(session)
        except InsufficientBalanceError:
            raise MentoringError('insufficient_points', "You don't have enough Roo Points for this session.", 409)
        except IntegrityError as exc:
            existing = MentorSession.objects.select_related('mentor__user', 'founder').filter(
                founder=founder, client_request_id=request_id).first()
            if existing is None:
                cause = getattr(exc, '__cause__', None)
                if getattr(getattr(cause, 'diag', None), 'constraint_name', '') == 'mentor_reservation_no_overlap':
                    raise MentoringError('slot_unavailable', 'A participant already has a session at that time.', 409) from exc
                raise
            return cls._replay(existing, mentor_id, starts_at), False
        # After commit, in this request thread, best effort. Under
        # ATOMIC_REQUESTS (staging) Django runs it when the request commits.
        transaction.on_commit(lambda: cls._notify_safely(session.pk))
        return session, True

    @classmethod
    def _notify_safely(cls, session_id):
        try:
            cls.notify_mentor(session_id)
        except Exception:
            # Notification trouble must never fail or alter a committed booking.
            logger.exception('mentor notification raised for %s', session_id)

    @staticmethod
    def _replay(existing, mentor_id, starts_at):
        if existing.mentor_id != mentor_id or existing.starts_at != starts_at:
            raise MentoringError('idempotency_conflict', 'That request id was used for a different session.', 409)
        return existing

    # ---- notification (best effort, never touches status)

    @classmethod
    def notify_mentor(cls, session_id):
        outcome = MentorSession.NOTIFY_FAILED
        try:
            session = MentorSession.objects.select_related('mentor__user', 'founder').get(pk=session_id)
            slack_id = session.mentor.user.slack_id
            if not slack_id:
                outcome = MentorSession.NOTIFY_SKIPPED
            else:
                from mlai.staging_integrations import require_staging_capability
                require_staging_capability('slack')
                from integrations.services.slack import SlackService
                text = (
                    f'New mentor request from {_display_name(session.founder)} for '
                    f'{session.starts_at.astimezone(ZoneInfo(session.mentor.timezone)):%a %d %b %H:%M} '
                    f'({session.mentor.timezone}). Open MLAI Chat to accept or decline. '
                    f'It expires {session.expires_at:%d %b %H:%M} UTC.'
                )
                ok, _ts = SlackService.send_dm(slack_id, text)
                outcome = MentorSession.NOTIFY_SENT if ok else MentorSession.NOTIFY_FAILED
        except Exception:
            logger.exception('mentor request notification failed for %s', session_id)
        try:
            MentorSession.objects.filter(pk=session_id).update(
                notification_status=outcome, notification_attempted_at=timezone.now(),
            )
        except Exception:
            logger.exception('could not record notification outcome for %s', session_id)
        return outcome

    # ---- meeting (best effort, never touches status)

    @classmethod
    def _create_meeting_safely(cls, session_id):
        try:
            cls.create_meeting(session_id)
        except Exception:
            logger.exception('mentor meeting creation raised for %s', session_id)

    @classmethod
    def create_meeting(cls, session_id):
        """Create the Meet link for an accepted video session. Returns the meeting status."""
        outcome, error, fields = MentorSession.MEETING_FAILED, 'unexpected', {}
        event_id = ''
        try:
            session = MentorSession.objects.select_related('mentor__user', 'founder').get(pk=session_id)
            if (
                session.status != MentorSession.STATUS_ACCEPTED
                or session.location_type != LOCATION_VIDEO
                or session.meet_link
            ):
                return session.meeting_status
            if not google.is_enabled():
                outcome, error = MentorSession.MEETING_UNAVAILABLE, 'google_off'
            else:
                def remember_event(known_id):
                    # Persist the event id before Google may create it, so a cancel
                    # can delete it even if this attempt dies or the reply is lost.
                    nonlocal event_id
                    event_id = known_id
                    MentorSession.objects.filter(
                        pk=session_id, status=MentorSession.STATUS_ACCEPTED,
                    ).update(calendar_event_id=known_id)

                try:
                    result = google.create_meeting(session, on_event=remember_event)
                    event_id = result['calendar_event_id'] or event_id
                    outcome, error = MentorSession.MEETING_CREATED, result['error']
                    fields = {
                        'meet_link': result['meet_link'], 'calendar_event_id': event_id,
                        'meeting_path': result['path'],
                    }
                except google.GoogleError as exc:
                    error = exc.code
        except Exception:
            logger.exception('mentor meeting creation failed for %s', session_id)
        try:
            saved = MentorSession.objects.filter(
                pk=session_id, status=MentorSession.STATUS_ACCEPTED,
            ).update(meeting_status=outcome, meeting_error=error, **fields)
            if not saved and event_id:
                # Cancelled while the link was being made: remove the invite.
                cls._delete_event_safely(session_id, event_id)
        except Exception:
            logger.exception('could not record meeting outcome for %s', session_id)
        return outcome

    @classmethod
    def _delete_event_safely(cls, session_id, event_id):
        try:
            if google.is_enabled():
                google.delete_event(event_id)
        except Exception:
            logger.exception('could not remove calendar event for %s', session_id)

    @classmethod
    def retry_meeting(cls, session_id, actor):
        """Mentor asks for the Meet link again after a failure."""
        session = cls._load_session(session_id, actor)
        if session.mentor.user_id != actor.pk:
            raise MentoringError('not_session_mentor', 'Only the mentor can do this.', 403)
        if session.status != MentorSession.STATUS_ACCEPTED or session.location_type != LOCATION_VIDEO:
            raise MentoringError('invalid_state', 'Only an accepted video session has a meeting.', 409)
        if session.meeting_status == MentorSession.MEETING_CREATED and session.meet_link:
            return session  # a retried call is a success
        if getattr(session, 'meeting_provisioning', {}).get('repair'):
            from .meeting_repair import process
            process(session.pk)
            return cls._load_session(session_id, actor)
        if (getattr(session.mentor, 'booking_mode', 'legacy_request') == 'instant'
                and not session.calendar_event_id and not session.calendar_snapshot):
            from .calendars import service as calendars
            from .meeting_repair import prepare, process
            target = calendars.calendar_target(session.mentor, verify=True)
            prepare(session.pk, connection_id=target['connection_id'], calendar_id=target['calendar_id'])
            process(session.pk)
            return cls._load_session(session_id, actor)
        now = timezone.now()
        stale_before = now - timedelta(seconds=MEETING_CLAIM_TIMEOUT_SECONDS)
        if (
            session.meeting_status == MentorSession.MEETING_PENDING
            and session.meeting_claimed_at and session.meeting_claimed_at > stale_before
        ):
            raise MentoringError('meeting_pending', 'The meeting link is still being created.', 409)
        # A pending claim with no recent timestamp is stale (the process died after
        # the commit): reclaim it. Google creation is idempotent and nothing is charged here.
        claimed = MentorSession.objects.filter(
            Q(meeting_status__in=(MentorSession.MEETING_FAILED, MentorSession.MEETING_UNAVAILABLE))
            | Q(meeting_status=MentorSession.MEETING_PENDING)
            & (Q(meeting_claimed_at__isnull=True) | Q(meeting_claimed_at__lte=stale_before)),
            pk=session.pk, status=MentorSession.STATUS_ACCEPTED,
        ).update(meeting_status=MentorSession.MEETING_PENDING, meeting_error='', meeting_claimed_at=now)
        if claimed:
            cls.create_meeting(session.pk)
        return MentorSession.objects.select_related('mentor__user', 'founder').get(pk=session.pk)

    # ---- transitions

    @classmethod
    def _load_for_update(cls, session_id, actor):
        return cls._load_session(session_id, actor, lock=True)

    @classmethod
    def _load_session(cls, session_id, actor, lock=False):
        try:
            query = MentorSession.objects.select_for_update() if lock else MentorSession.objects
            session = query.select_related('mentor__user', 'founder').get(pk=session_id)
        except (MentorSession.DoesNotExist, ValueError, TypeError):
            raise MentoringError('session_not_found', 'Session not found.', 404)
        if actor.pk not in (session.founder_id, session.mentor.user_id):
            raise MentoringError('session_not_found', 'Session not found.', 404)
        return session

    @classmethod
    def _transition(cls, session_id, actor, *, require_mentor, target, calendar_check=None):
        expired = False
        initial = cls._load_session(session_id, actor)
        with transaction.atomic():
            _lock_users(initial.founder_id, initial.mentor.user_id)
            _lock_keys(*(f'mentoring:principal:{uid}' for uid in (initial.founder_id, initial.mentor.user_id)))
            session = cls._load_for_update(session_id, actor)
            _lock_keys(f'mentoring:mentor:{session.mentor_id}')
            if require_mentor and session.mentor.user_id != actor.pk:
                raise MentoringError('not_session_mentor', 'Only the mentor can do this.', 403)
            if session.status == target:
                return session  # a retried call is a success
            session = cls._apply_settlement(session)
            # Mark done can itself trigger auto-completion. Re-running the
            # transition would raise invalid_state and roll back its credit.
            if session.status == target:
                return session
            if session.status == MentorSession.STATUS_EXPIRED:
                # Leave the atomic block normally so the refund commits, then report.
                expired = True
            else:
                if target == MentorSession.STATUS_ACCEPTED:
                    from . import conflicts
                    conflicts.validate(session.mentor, calendar_check)
                    if any(scheduling.overlaps(session.starts_at - timedelta(minutes=session.buffer_before_minutes),
                            session.ends_at + timedelta(minutes=session.buffer_after_minutes), a, b) for a, b in calendar_check['busy']):
                        raise MentoringError('slot_unavailable', 'The calendar is no longer free.', 409)
                handler = getattr(cls, f'_do_{target}')
                handler(session, actor, timezone.now())
        if expired:
            raise MentoringError('request_expired', 'This request has expired.', 409)
        return session

    @classmethod
    def accept(cls, session_id, actor):
        initial = cls._load_session(session_id, actor)
        if initial.mentor.user_id != actor.pk:
            raise MentoringError('not_session_mentor', 'Only the mentor can do this.', 403)
        if initial.status == MentorSession.STATUS_ACCEPTED:
            return initial
        cls._need(initial, MentorSession.STATUS_REQUESTED)
        from . import conflicts
        check = conflicts.preflight(initial.mentor,
            initial.starts_at - timedelta(minutes=initial.buffer_before_minutes),
            initial.ends_at + timedelta(minutes=initial.buffer_after_minutes))
        return cls._transition(session_id, actor, require_mentor=True, target=MentorSession.STATUS_ACCEPTED, calendar_check=check)

    @classmethod
    def decline(cls, session_id, actor):
        return cls._transition(session_id, actor, require_mentor=True, target=MentorSession.STATUS_DECLINED)

    @classmethod
    def cancel(cls, session_id, actor):
        return cls._transition(session_id, actor, require_mentor=False, target=MentorSession.STATUS_CANCELLED)

    @classmethod
    def complete(cls, session_id, actor):
        return cls._transition(session_id, actor, require_mentor=True, target=MentorSession.STATUS_COMPLETED)

    @staticmethod
    def _need(session, *allowed):
        if session.status not in allowed:
            raise MentoringError(
                'invalid_state', f'This session is {session.status} and cannot be changed that way.', 409,
            )

    @classmethod
    def _do_accepted(cls, session, actor, now):
        cls._need(session, MentorSession.STATUS_REQUESTED)
        if now >= session.starts_at:
            raise MentoringError('session_started', 'The session start time has passed.', 409)
        if MentorSession.objects.filter(
            mentor=session.mentor, status=MentorSession.STATUS_ACCEPTED,
            starts_at__lt=session.ends_at, ends_at__gt=session.starts_at,
        ).exclude(pk=session.pk).exists():
            raise MentoringError('slot_unavailable', 'You already accepted a session at that time.', 409)
        _charge_founder(session)
        session.status = MentorSession.STATUS_ACCEPTED
        session.responded_at = now
        if session.location_type == LOCATION_VIDEO:
            if google.is_enabled():
                session.meeting_status = MentorSession.MEETING_PENDING
                session.meeting_claimed_at = now
                # After the charge commits, best effort, like the Slack DM.
                pk = session.pk
                transaction.on_commit(lambda: cls._create_meeting_safely(pk))
            else:
                session.meeting_status = MentorSession.MEETING_UNAVAILABLE
                session.meeting_error = 'google_off'
        session.save()

    @classmethod
    def _do_declined(cls, session, actor, now):
        cls._need(session, MentorSession.STATUS_REQUESTED)
        # Nothing was charged for a request, so there is nothing to refund.
        session.status = MentorSession.STATUS_DECLINED
        session.responded_at = now
        session.save()
        _release_reservations(session)

    @classmethod
    def _do_cancelled(cls, session, actor, now):
        cls._need(session, MentorSession.STATUS_REQUESTED, MentorSession.STATUS_ACCEPTED)
        # Not allowed once the session has started (operator decision 20-10-26),
        # by either side. Before the start: refund only if the founder was
        # charged (the mentor had accepted).
        if now >= session.starts_at:
            raise MentoringError('session_started', 'This session has already started and can no longer be cancelled.', 409)
        _refund_charge(session, actor_slack_id=actor.slack_id)
        is_instant = getattr(session, 'booking_mode', 'legacy_request') == 'instant'
        if is_instant:
            from .instant_booking import mark_cancelled_cleanup
            mark_cancelled_cleanup(session)
        elif session.calendar_event_id and not getattr(session, 'meeting_provisioning', {}).get('repair'):
            event_id = session.calendar_event_id
            transaction.on_commit(lambda: cls._delete_event_safely(session.pk, event_id))
        session.status = MentorSession.STATUS_CANCELLED
        session.cancelled_at = now
        session.cancelled_by = actor
        session.save()
        if not is_instant and not getattr(session, 'meeting_provisioning', {}).get('cleanup_pending'):
            _release_reservations(session)

    @classmethod
    def _do_completed(cls, session, actor, now):
        cls._need(session, MentorSession.STATUS_ACCEPTED)
        if now < session.ends_at:
            raise MentoringError('session_not_ended', 'The session has not ended yet.', 409)
        _pay_mentor(session)
        session.status = MentorSession.STATUS_COMPLETED
        session.completed_at = now
        session.save()
        _release_reservations(session)
