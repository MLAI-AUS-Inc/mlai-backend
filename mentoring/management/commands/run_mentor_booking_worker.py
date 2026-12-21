"""Poll only paid, unconfirmed work. The normal sweep remains a fallback."""
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from time import sleep

from django.core.management.base import BaseCommand
from django.db import close_old_connections, connections
from django.db.models import Q
from django.utils import timezone

from mentoring.instant_booking import process_attempt
from mentoring.models import MentorBookingAttempt

CAPACITY = 2
INTERVAL = 0.5


def due(limit):
    """The indexed outbox is the wake-up signal, visible only after commit."""
    now = timezone.now()
    return list(MentorBookingAttempt.objects.filter(
        Q(lease_until=None) | Q(lease_until__lte=now),
        status__in=('provisioning', 'reconciling'), next_attempt_at__lte=now,
    ).order_by('next_attempt_at').values_list('pk', 'generation')[:limit])


def run_one(pk, generation):
    try:
        process_attempt(pk, expected_generation=generation, source='worker')
    finally:
        connections.close_all()


class Command(BaseCommand):
    help = 'Pick up committed instant mentor bookings independently of discovery.'

    def handle(self, **options):
        marker = Path('/tmp/mlai-mentor-booking.ok')
        marker.unlink(missing_ok=True)
        active = set()
        with ThreadPoolExecutor(max_workers=CAPACITY) as pool:
            while True:
                close_old_connections()
                for pk, generation in due(CAPACITY - len(active)):
                    active.add(pool.submit(run_one, pk, generation))
                marker.touch()
                if active:
                    done, active = wait(active, timeout=INTERVAL)
                    for future in done:
                        future.result()  # Surface unexpected failures for restart.
                else:
                    sleep(INTERVAL)
