"""Render an optional, participant-only calendar copy without scheduling messages."""
from datetime import timezone as utc
import re
import uuid

from django.db.models import Q
from django.utils import timezone

from .models import MentorSession
from .service import MentoringError


def _text(value):
    return (value.replace('\\', '\\\\').replace('\r\n', '\n').replace('\r', '\n')
            .replace('\n', '\\n').replace(';', '\\;').replace(',', '\\,'))


def _fold(line):
    """RFC 5545 includes the continuation space in the 75-octet limit."""
    result = bytearray()
    width = 0
    for char in line:
        encoded = char.encode('utf-8')
        if width + len(encoded) > 75:
            result.extend(b'\r\n ')
            width = 1
        result.extend(encoded)
        width += len(encoded)
    return bytes(result) + b'\r\n'


def _stamp(value):
    return value.astimezone(utc.utc).strftime('%Y%m%dT%H%M%SZ')


def calendar_copy(session_id, actor):
    """Read current accepted times only. Never settle, sync or invite on GET."""
    session = MentorSession.objects.filter(
        Q(founder_id=actor.pk) | Q(mentor__user_id=actor.pk),
        pk=session_id, status=MentorSession.STATUS_ACCEPTED, ends_at__gt=timezone.now(),
    ).only('id', 'location_type', 'meeting_status', 'meet_link', 'starts_at',
           'ends_at', 'updated_at').first()
    if session is None:
        raise MentoringError('session_not_found', 'Session not found.', 404)

    description = 'Vibe Mentoring at MLAI space'
    if session.location_type == 'video':
        if session.meeting_status != MentorSession.MEETING_CREATED or not re.fullmatch(
            r'https://meet\.google\.com/[a-z]+-[a-z]+-[a-z]+', session.meet_link or ''
        ):
            raise MentoringError('meeting_pending', 'A verified Meet link is not available yet.', 409)
        description = f'Join Google Meet: {session.meet_link}'
    uid = uuid.uuid5(uuid.NAMESPACE_URL, f'https://chat.mlai.au/mentoring/calendar/{session.pk}')
    return b''.join(_fold(line) for line in (
        'BEGIN:VCALENDAR', 'VERSION:2.0', 'PRODID:-//MLAI//Vibe Mentoring//EN',
        'BEGIN:VEVENT', f'UID:{uid}@chat.mlai.au', f'DTSTAMP:{_stamp(session.updated_at)}',
        f'DTSTART:{_stamp(session.starts_at)}', f'DTEND:{_stamp(session.ends_at)}',
        'SUMMARY:Vibe Mentoring', 'DESCRIPTION:' + _text(description),
        'END:VEVENT', 'END:VCALENDAR',
    ))
