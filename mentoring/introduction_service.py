"""Mentor introduction contracts. Storage I/O stays outside database transactions."""
import math
import re
import uuid
from datetime import timedelta
from io import BytesIO

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from community_chat.deletion_tasks import deletion_pending
from community_chat.models import AccountDeletionRequest
from . import introduction_storage as store
from .introduction_models import MentorIntroCleanup, MentorIntroState, MentorIntroVersion
from .models import MentorProfile
from .service import MentoringError, MentoringService, _lock_users

MAX_BYTES = 200 * 1024 * 1024
MAX_DURATION_MS = 60_000
TYPES = {'video/mp4', 'video/quicktime', 'video/webm', 'video/x-m4v'}
APPROVED = {'approved_queued', 'approved_processing', 'approved_failed'}
ACTIVE_DRAFT = APPROVED | {'awaiting_upload', 'queued', 'processing', 'awaiting_framing', 'ready_for_review', 'failed'}
GRANT_LIFETIME = timedelta(minutes=5)
UPLOAD_LIFETIME = timedelta(minutes=15)
CLEANUP_DELAY = timedelta(minutes=30)


def reject(code, detail, status=400):
    raise MentoringError(code, detail, status)


def enabled(user, *, owner=False):
    if not getattr(settings, 'MENTOR_INTRODUCTIONS_ENABLED', False):
        return False
    cohort = getattr(settings, 'MENTOR_INTRO_OWNER_IDS' if owner else 'MENTOR_INTRO_VIEWER_IDS', '')
    return not cohort or str(user.pk) in {part.strip() for part in cohort.split(',')}


def public_summary(version):
    if version is None:
        return None
    vid = str(version.id)
    return {'version': vid, 'duration_ms': version.duration_ms, 'poster_ref': vid, 'preview_ref': vid}



def centered_crop(width, height, position=0.5):
    w = min(1, 9 * height / (16 * width))
    h = min(1, 16 * width / (9 * height))
    return {'x': (1 - w) * position, 'y': (1 - h) * position, 'width': w, 'height': h}


def descriptor(v):
    if not v:
        return None
    return {'version': str(v.pk), 'state': v.state.removeprefix('approved_'), 'approved': v.state in APPROVED,
            'duration_ms': v.duration_ms,
            'source_width': v.source_width, 'source_height': v.source_height, 'captions': v.captions,
            'silent': v.silent, 'caption_language': v.caption_language, 'error_code': v.error_code,
            'updated_at': v.updated_at.isoformat(), 'expires_at': (v.updated_at + timedelta(days=7)).isoformat()
            if v.state != 'published' else None}


def status_of(state):
    return {'revision': state.revision if state else 0, 'draft': descriptor(state.draft) if state else None,
            'published': descriptor(state.published) if state else None,
            'limits': {'max_bytes': MAX_BYTES, 'max_duration_ms': MAX_DURATION_MS}}


def mentor_for(user, lock=False):
    if lock:
        _lock_users(user.pk)
    if not enabled(user, owner=True) or deletion_pending(user.pk):
        reject('mentor_introduction_unavailable', 'Video introductions are unavailable.', 404)
    qs = MentorProfile.objects.select_for_update(of=('self',)) if lock else MentorProfile.objects
    p = qs.filter(user_id=user.pk, is_active=True).first()
    if p is None:
        reject('mentor_inactive', 'An active mentor profile is required.', 403)
    return p


def owner_state(user, lock=False):
    mentor = mentor_for(user, lock)
    if lock:
        return MentorIntroState.objects.select_for_update().get_or_create(mentor=mentor)[0]
    return MentorIntroState.objects.select_related('draft', 'published').filter(mentor=mentor).first()


def owner_status(user):
    return status_of(owner_state(user))


def check_revision(state, data):
    if type(data.get('revision')) is not int or state.revision != data['revision']:
        reject('introduction_changed', 'Your introduction changed. Refresh before trying again.', 409)


def check_draft(state, version, permitted):
    if state is None or state.draft_id != version:
        reject('introduction_not_found', 'This draft is no longer available.', 404)
    if state.draft.state not in permitted:
        reject('introduction_state_changed', 'Refresh to see the current processing state.', 409)
    return state.draft


def bump(state):
    state.revision += 1
    state.save()


def schedule_cleanup(prefix, delay=CLEANUP_DELAY):
    MentorIntroCleanup.objects.update_or_create(prefix=prefix, defaults={'due': timezone.now() + delay})


def retire(v, reason):
    if v is None:
        return
    v.state, v.claim, v.lease_until = reason, None, None
    v.captions, v.caption_language, v.manifest = [], '', {}
    v.save(update_fields=['state', 'claim', 'lease_until', 'captions', 'caption_language', 'manifest', 'updated_at'])
    schedule_cleanup(store.prefix(v.pk))


def _uuid(value):
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        reject('invalid_id', 'A valid request identifier is required.')


def begin(user, data):
    rid = _uuid(data.get('client_request_id'))
    content_type = str(data.get('content_type', '')).lower().split(';')[0].strip()
    size, capture = data.get('size_bytes'), data.get('capture', False)
    if content_type not in TYPES or type(size) is not int or not (0 < size <= MAX_BYTES) or type(capture) is not bool:
        reject('invalid_video', 'Choose an MP4, MOV or WebM file up to 200 MiB.')
    with transaction.atomic():
        state = owner_state(user, lock=True)
        v = MentorIntroVersion.objects.filter(mentor_id=state.mentor_id, client_request_id=rid).first()
        if v is None:
            recent = MentorIntroVersion.objects.filter(mentor_id=state.mentor_id, created_at__gt=timezone.now()-timedelta(hours=1))
            if recent.count() >= 8:
                reject('introduction_upload_limit', 'You have reached the hourly upload limit.', 429)
            retire(state.draft, 'superseded')
            v = MentorIntroVersion.objects.create(mentor_id=state.mentor_id, client_request_id=rid,
                                                  content_type=content_type, size_bytes=size, capture=capture)
            state.draft = v
            bump(state)
        elif (v.size_bytes, v.content_type, v.capture) != (size, content_type, capture) or state.draft_id != v.pk:
            reject('introduction_changed', 'Start a new upload for this file.', 409)
        elif v.state != 'awaiting_upload':
            return {**status_of(state), 'version': str(v.pk), 'upload_method': None}
    expiry = min(timezone.now() + UPLOAD_LIFETIME, v.created_at + timedelta(hours=24))
    if expiry <= timezone.now():
        reject('introduction_upload_expired', 'Start a new upload for this file.', 410)
    return store.upload_grant(v, expiry)


def validate_crop(crop):
    if not isinstance(crop, dict) or set(crop) != {'x', 'y', 'width', 'height'}:
        reject('invalid_crop', 'Choose a valid 9:16 framing.')
    if any(type(n) not in (float, int) or not math.isfinite(n) or n < 0 or n > 1 for n in crop.values()):
        reject('invalid_crop', 'Choose a valid 9:16 framing.')
    if min(crop['width'], crop['height']) <= 0 or crop['x'] + crop['width'] > 1.000001 or crop['y'] + crop['height'] > 1.000001:
        reject('invalid_crop', 'The crop falls outside the frame.')
    return crop


def complete(user, version, data):
    crop = validate_crop(data['crop']) if data.get('crop') is not None else None
    state = owner_state(user)
    v = check_draft(state, version, ACTIVE_DRAFT)
    if v.state != 'awaiting_upload':
        return status_of(state)
    info = store.source_info(v)
    if info is None:
        reject('upload_missing', 'Upload the full file before continuing.', 409)
    generation, size, mime = info
    if size != v.size_bytes or mime != v.content_type:
        reject('invalid_video', 'The uploaded file does not match this upload.')
    with transaction.atomic():
        state = owner_state(user, True)
        v = check_draft(state, version, ACTIVE_DRAFT)
        if v.state == 'awaiting_upload':
            v.source_generation, v.crop, v.state = generation, crop, 'queued'
            v.save()
            bump(state)
        return status_of(state)


def edit_framing(user, version, data):
    crop = validate_crop(data.get('crop'))
    with transaction.atomic():
        state = owner_state(user, True)
        v = check_draft(state, version, {'awaiting_framing'})
        check_revision(state, data)
        validate_ratio(crop, v.source_width, v.source_height)
        v.crop, v.state, v.attempts, v.next_attempt = crop, 'queued', 0, timezone.now()
        v.save()
        bump(state)
        return status_of(state)


def validate_ratio(crop, width, height):
    w, h = crop['width'] * width, crop['height'] * height
    if min(w, h) < 2 or abs(w - h * 9 / 16) > max(2, w * 0.005):
        reject('invalid_crop', 'Choose a 9:16 portrait region.')


def validate_cues(data, duration):
    cues, lang, silent = data.get('cues', []), data.get('language', ''), data.get('silent', False)
    if type(silent) is not bool or not isinstance(cues, list) or len(cues) > 120 or not isinstance(lang, str) or len(lang) > 32:
        reject('invalid_captions', 'Enter valid timed captions.')
    if silent and not cues:
        return [], '', True
    if silent or not cues or not re.fullmatch(r'[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8})*', lang):
        reject('invalid_captions', 'Choose a caption language and add timed cues.')
    checked, last = [], 0
    for cue in cues:
        if not isinstance(cue, dict):
            reject('invalid_captions', 'Each cue needs timing and text.')
        a, b, text = cue.get('start_ms'), cue.get('end_ms'), cue.get('text')
        if (type(a) is not int or type(b) is not int or not (last <= a < b <= duration) or not isinstance(text, str)
                or not text.strip() or len(text) > 500 or any(ord(c) < 32 and c not in '\n\t' for c in text)):
            reject('invalid_captions', 'Check the timing and text of each cue.')
        checked.append({'start_ms': a, 'end_ms': b, 'text': ' '.join(text.split())})
        last = b
    return checked, lang, False


def vtt(cues):
    from html import escape
    def stamp(ms):
        return f'{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02}.{ms % 1000:03}'
    return ('WEBVTT\n\n' + '\n\n'.join(f"{stamp(c['start_ms'])} --> {stamp(c['end_ms'])}\n{escape(c['text'], quote=False)}"
                                          for c in cues) + '\n').encode()


def caption_target(state, version):
    if state and state.published_id == version:
        return state.published
    return check_draft(state, version, {'ready_for_review'})


def captions(user, version, data):
    state = owner_state(user)
    v = caption_target(state, version)
    check_revision(state, data)
    cues, lang, silent = validate_cues(data, v.duration_ms)
    ref = None
    if cues:
        path = store.prefix(v.pk) + f'captions/{uuid.uuid4()}.vtt'
        schedule_cleanup(path)
        ref = store.put(path, BytesIO(vtt(cues)), 'text/vtt; charset=utf-8')
    with transaction.atomic():
        state = owner_state(user, True)
        v = caption_target(state, version)
        check_revision(state, data)
        old = v.manifest.pop('captions', None)
        if old:
            schedule_cleanup(old['key'])
        if ref:
            v.manifest['captions'] = ref
        v.captions, v.caption_language, v.silent = cues, lang, silent
        v.save()
        bump(state)
        return status_of(state)


def publish_locked(state, v):
    retire(state.published, 'superseded')
    v.state = 'published'
    schedule_cleanup(store.source_key(v.pk), timedelta(hours=24))
    if v.manifest.get('framing'):
        schedule_cleanup(v.manifest.pop('framing')['key'])
    v.save()
    state.published, state.draft = v, None


def change(user, version, data, action):
    with transaction.atomic():
        state = owner_state(user, True)
        if action in ('approve', 'publish') and state.published_id == version:
            return status_of(state)
        if action in ('discard', 'remove'):
            field = 'draft' if action == 'discard' else 'published'
            target = getattr(state, field)
            if target is None or target.pk != version:
                expected = 'removed' if action == 'remove' else 'discarded'
                if MentorIntroVersion.objects.filter(pk=version, mentor_id=state.mentor_id, state=expected).exists():
                    return status_of(state)
                reject('introduction_not_found', 'This version is no longer current.', 404)
            check_revision(state, data)
            retire(target, 'discarded' if action == 'discard' else 'removed')
            setattr(state, field, None)
        elif action == 'approve':
            v = check_draft(state, version, {'awaiting_framing', 'ready_for_review'} | APPROVED)
            if v.state in APPROVED:
                return status_of(state)
            check_revision(state, data)
            position = data.get('position', 0.5)
            if type(position) not in (int, float) or not 0 <= position <= 1:
                reject('invalid_crop', 'Choose a position inside the frame.')
            if v.state == 'awaiting_framing':
                v.crop = centered_crop(v.source_width, v.source_height, position)
                validate_ratio(v.crop, v.source_width, v.source_height)
            v.state, v.attempts, v.next_attempt = 'approved_queued', 0, timezone.now()
            v.save()
        elif action == 'publish':
            v = check_draft(state, version, {'ready_for_review'})
            check_revision(state, data)
            if not v.silent and not v.manifest.get('captions'):
                reject('captions_required', 'Save captions or confirm the film has no meaningful audio.', 409)
            publish_locked(state, v)
        else:
            v = check_draft(state, version, {'failed', 'approved_failed'})
            check_revision(state, data)
            if v.error_code not in {'media_processing_unavailable', 'storage_unavailable'}:
                reject('retry_unavailable', 'Choose another video to retry.', 409)
            v.state = 'approved_queued' if v.state == 'approved_failed' else 'queued'
            v.error_code, v.attempts, v.next_attempt = '', 0, timezone.now()
            v.save()
        bump(state)
        return status_of(state)


def grants(v, kinds):
    expiry = timezone.now() + GRANT_LIFETIME
    return {'version': str(v.pk), 'expires_at': expiry.isoformat(),
            **{kind + '_url': store.sign(v.manifest[kind], expiry) if v.manifest.get(kind) else None for kind in kinds}}


def owner_playback(user, version):
    state = owner_state(user)
    if state is not None:
        for item in (state.draft, state.published):
            if item and item.id == version:
                return grants(item, ('video', 'preview', 'poster', 'captions', 'framing'))
    reject('introduction_not_found', 'Introduction unavailable.', 404)


def visible(user):
    if not enabled(user) or deletion_pending(user.pk):
        reject('mentor_introduction_unavailable', 'Video introductions are unavailable.', 404)
    pending = AccountDeletionRequest.objects.exclude(status=AccountDeletionRequest.Status.COMPLETED).exclude(user_id=None)
    directory = MentoringService.directory_profiles().values('pk')
    return MentorIntroState.objects.filter(mentor_id__in=directory, mentor__user__is_active=True,
                                          published__state='published').exclude(mentor__user_id__in=pending.values('user_id')).select_related('published')


def member_playback(user, mentor_id, expected, preview):
    row = visible(user).filter(mentor_id=mentor_id).first()
    if not row:
        reject('introduction_not_found', 'Introduction unavailable.', 404)
    if expected and _uuid(expected) != row.published_id:
        reject('introduction_changed', 'This introduction has changed.', 409)
    return grants(row.published, ('preview',) if preview else ('poster', 'preview', 'video', 'captions'))


def posters(user, data):
    ids = data.get('versions')
    if not isinstance(ids, list) or len(ids) > 32:
        reject('invalid_versions', 'Request up to 32 card posters.')
    expiry = timezone.now() + GRANT_LIFETIME
    items = visible(user).filter(published_id__in=[_uuid(i) for i in ids])
    return {'posters': {str(s.published_id): store.sign(s.published.manifest['poster'], expiry) for s in items},
            'expires_at': expiry.isoformat()}
