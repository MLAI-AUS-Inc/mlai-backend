"""Process leased introduction jobs, expire stale drafts and remove unreferenced objects."""
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import uuid

from django.db import transaction
from django.db.models import Q
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django.utils import timezone

from . import introduction_storage as store
from .introduction_models import MentorIntroCleanup, MentorIntroState, MentorIntroVersion
from .introduction_service import APPROVED, bump, publish_locked, retire, schedule_cleanup, vtt
from .models import MentorProfile
from .service import MentoringError


LEASE = timedelta(minutes=12)


@receiver(pre_delete, sender=MentorIntroVersion, dispatch_uid='mentoring.cleanup_intro_version')
def cleanup_deleted_version(sender, instance, **kwargs):
    # Persist cleanup inside the caller's transaction, before FK cascades lose the keys.
    if instance.state != 'erased':
        schedule_cleanup(store.prefix(instance.pk))


def prepare_profile_erasure(user_id):
    """Keep deletion open until storage readback verifies every version prefix."""
    mentor = MentorProfile.objects.select_for_update(of=('self',)).filter(user_id=user_id).first()
    if not mentor:
        return True
    versions = MentorIntroVersion.objects.filter(mentor=mentor)
    to_retire = versions.exclude(state__in=('erasing', 'erased'))
    for version in to_retire:
        retire(version, 'erasing')
    MentorIntroState.objects.filter(mentor=mentor).delete()
    return not versions.exclude(state='erased').exists()


def lock_current(mentor_id, version_id):
    if not MentorProfile.objects.select_for_update().filter(pk=mentor_id).exists():
        return None
    s = MentorIntroState.objects.select_for_update().filter(mentor_id=mentor_id).first()
    return s if s and s.draft_id == version_id else None


def claim():
    now = timezone.now()
    due = Q(state__in=('queued', 'approved_queued'), next_attempt__lte=now) | Q(
        state__in=('processing', 'approved_processing'), lease_until__lte=now)
    candidates = MentorIntroVersion.objects.filter(due).order_by('next_attempt').values_list('mentor_id', 'pk')[:10]
    for mentor_id, vid in candidates:
        with transaction.atomic():
            s = lock_current(mentor_id, vid)
            if not s or not MentorIntroVersion.objects.filter(pk=vid).filter(due).exists():
                continue
            v = s.draft
            prefix = 'approved_' if v.state in APPROVED else ''
            if v.attempts >= 4:
                v.state, v.error_code, v.claim, v.lease_until = prefix + 'failed', 'media_processing_unavailable', None, None
                v.save()
                bump(s)
                continue
            v.state, v.claim, v.lease_until = prefix + 'processing', uuid.uuid4(), now + LEASE
            v.attempts += 1
            v.save()
            schedule_cleanup(store.prefix(vid) + f'attempts/{v.claim}/')
            return v
    return None


def renew(v):
    return MentorIntroVersion.objects.filter(pk=v.pk, state=v.state, claim=v.claim).update(
        lease_until=timezone.now()+LEASE) == 1


def finish(v, result=None, error='', retryable=False, caption_data=None):
    with transaction.atomic():
        s = lock_current(v.mentor_id, v.pk)
        live = s.draft if s else None
        if not live or live.claim != v.claim or live.state not in ('processing', 'approved_processing'):
            return False
        if error:
            retry = retryable and live.attempts < 4
            prefix = 'approved_' if live.state in APPROVED else ''
            live.state, live.error_code = prefix + ('queued' if retry else 'failed'), error
            live.next_attempt = timezone.now() + timedelta(seconds=15 * 2 ** live.attempts)
        else:
            manifest, live.source_width, live.source_height, live.duration_ms = result
            for name in manifest.keys() & live.manifest.keys():
                schedule_cleanup(live.manifest[name]['key'])
            live.manifest.update(manifest)
            if live.state == 'approved_processing':
                if caption_data is not None:
                    live.captions, live.caption_language, live.silent = caption_data
                if not live.silent and not live.manifest.get('captions'):
                    raise RuntimeError('Approved introduction is missing captions')
                publish_locked(s, live)
            else:
                live.state = 'ready_for_review' if live.crop is not None else 'awaiting_framing'
            live.error_code = ''
        live.claim, live.lease_until = None, None
        live.save()
        bump(s)
        return True


def process_one():
    from . import introduction_codec as codec
    v = claim()
    if not v:
        return False
    try:
        with TemporaryDirectory(prefix='mentor-intro-') as tmp:
            source = Path(tmp, 'source')
            store.download_source(v, source)
            if source.stat().st_size != v.size_bytes:
                raise MentoringError('invalid_video', 'Source size changed.', 400)
            if not renew(v):
                return True
            outputs, width, height, length = codec.encode(source, v.crop, v.capture)
            if not renew(v):
                return True
            caption_data = None
            if v.state == 'approved_processing' and not (v.silent or v.manifest.get('captions')):
                from .introduction_transcription import transcribe
                caption_data = transcribe(outputs['video'][0], length)
                if caption_data[0]:
                    track = source.parent / 'captions.vtt'
                    track.write_bytes(vtt(caption_data[0]))
                    outputs['captions'] = (track, 'text/vtt; charset=utf-8')
                if not renew(v):
                    return True
            manifest = {}
            for kind, (path, mime) in outputs.items():
                with path.open('rb') as data:
                    manifest[kind] = store.put(store.prefix(v.pk) + f'attempts/{v.claim}/{path.name}', data, mime)
            finish(v, (manifest, width, height, length), caption_data=caption_data)
    except MentoringError as exc:
        finish(v, error=exc.code)
    except (ValueError, ArithmeticError, KeyError, UnicodeError):
        finish(v, error='invalid_video')
    except Exception:
        # Diagnostics may include private object paths or signed URIs.
        finish(v, error='media_processing_unavailable', retryable=True)
    return True


def expire_drafts(limit):
    now = timezone.now()
    expired = Q(state='awaiting_upload', created_at__lt=now-timedelta(hours=24)) | Q(
        state__in=('awaiting_framing', 'ready_for_review', 'failed', 'approved_failed'), updated_at__lt=now-timedelta(days=7))
    for mentor_id, vid in MentorIntroVersion.objects.filter(expired).values_list('mentor_id', 'pk')[:limit]:
        with transaction.atomic():
            s = lock_current(mentor_id, vid)
            if s and MentorIntroVersion.objects.filter(pk=vid).filter(expired).exists():
                retire(s.draft, 'expired')
                s.draft = None
                bump(s)


def clean_objects(limit):
    for job in MentorIntroCleanup.objects.filter(due__lte=timezone.now()).order_by('due')[:limit]:
        # Jobs are immutable-prefix scoped. Sources for published versions can expire;
        # the public film stays independently accessible from its verified derivatives.
        vid = uuid.UUID(job.prefix.split('/')[1])
        version = MentorIntroVersion.objects.filter(pk=vid, state__in=(
            'awaiting_upload', 'queued', 'processing', 'ready_for_review', 'awaiting_framing', 'failed', 'published', *APPROVED)).first()
        keep = set()
        if version:
            keep = {(item['key'], item['generation']) for item in version.manifest.values()}
            if version.source_generation and version.state != 'published':
                keep.add((store.source_key(vid), version.source_generation))
            if version.claim and str(version.claim) in job.prefix and version.lease_until and version.lease_until > timezone.now():
                continue
        try:
            store.cleanup_prefix(job.prefix, keep)
            if job.prefix == store.prefix(vid) and not keep:
                if store.has_objects(job.prefix):
                    raise IOError('Object removal pending')
        except Exception:
            MentorIntroCleanup.objects.filter(pk=job.pk, due=job.due).update(due=timezone.now()+timedelta(minutes=5))
        else:
            with transaction.atomic():
                if job.prefix == store.prefix(vid) and not keep:
                    MentorIntroVersion.objects.filter(pk=vid, state='erasing').update(state='erased')
                MentorIntroCleanup.objects.filter(pk=job.pk, due=job.due).delete()
