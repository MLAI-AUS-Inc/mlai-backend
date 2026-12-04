import json
import time

from django.core.management.base import BaseCommand
from django.db.models import Count, Min
from django.utils import timezone
from mentoring.introduction_models import MentorIntroCleanup, MentorIntroVersion
from mentoring.introduction_worker import clean_objects, expire_drafts, process_one


class Command(BaseCommand):
    help = 'Process leased mentor video jobs and retry private storage cleanup.'

    def add_arguments(self, parser):
        parser.add_argument('--once', action='store_true', help='Handle one job and cleanup batch.')

        parser.add_argument('--status', action='store_true', help='Report aggregate job health without processing media.')

    def handle(self, *, once=False, status=False, **options):
        if status:
            now = timezone.now()
            versions = MentorIntroVersion.objects
            oldest = versions.filter(state__in=('queued', 'approved_queued')).aggregate(first=Min('next_attempt'))['first']
            self.stdout.write(json.dumps({
                'states': dict(versions.values('state').annotate(total=Count('pk')).values_list('state', 'total')),
                'oldest_due_seconds': max(0, int((now-oldest).total_seconds())) if oldest else 0,
                'expired_leases': versions.filter(state__in=('processing', 'approved_processing'), lease_until__lt=now).count(),
                'cleanup_due': MentorIntroCleanup.objects.filter(due__lte=now).count(),
            }))
            return
        while True:
            expire_drafts(12)
            clean_objects(12)
            worked = process_one()
            if once:
                return
            if not worked:
                time.sleep(2)
