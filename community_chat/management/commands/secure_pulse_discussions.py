"""Offline cutover for open relay threads linked to restricted Pulse updates."""
import hashlib
import os
from urllib.parse import urlparse
from uuid import UUID

import psycopg
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from community_chat.startups.publication import approved_updates
from community_chat.volunteer.badges.relay_scopes import update_room
from startup_updates.models import MonthlyUpdateApproval


def restricted_ids():
    """Previously committee-shared updates, excluding current Public approvals."""
    public = approved_updates("public").values("pk")
    return MonthlyUpdateApproval.objects.filter(
        revision__audience="community", audience_visibility=["community"],
    ).exclude(revision__draft_id__in=public).values_list("revision__draft_id", flat=True).distinct()


def secure_rooms(conn, *, host, tenant, update_ids, apply_digest=None):
    """Archive canonical rooms and end existing access without deleting events."""
    if not apply_digest:
        conn.execute("SET TRANSACTION READ ONLY")
    conn.execute("SET LOCAL lock_timeout = '5s'")
    conn.execute("SET LOCAL statement_timeout = '30s'")
    if not conn.execute("SELECT 1 FROM communities WHERE id=%s AND lower(host)=%s", (tenant, host)).fetchone():
        raise CommandError("Relay host and community ID do not match.")
    if apply_digest:
        # The entire relay fleet must be drained before applying the reviewed plan.
        conn.execute("LOCK TABLE channels, channel_members IN SHARE ROW EXCLUSIVE MODE")
    expected = {UUID(update_room(pk)): f"startup-update-{pk}" for pk in update_ids}
    rooms = []
    for room_id, name in conn.execute("""
        SELECT c.id, c.name FROM channels c
        WHERE c.community_id=%s AND c.id=ANY(%s::uuid[]) AND c.channel_type='stream'
          AND c.deleted_at IS NULL AND (c.visibility='open' OR EXISTS (
              SELECT 1 FROM channel_members m WHERE m.community_id=c.community_id
              AND m.channel_id=c.id AND m.removed_at IS NULL))
        ORDER BY c.id
    """, (tenant, list(expected))):
        if expected[room_id] != name:
            raise CommandError("Unexpected room name. Review the relay inventory before cutover.")
        rooms.append(room_id)
    digest = hashlib.sha256(f"{host}|{tenant}|{','.join(map(str, rooms))}".encode()).hexdigest()
    if apply_digest:
        if apply_digest != digest:
            raise CommandError("Room inventory changed. Review the dry run again.")
        conn.execute("""
            UPDATE channels SET visibility='private', archived_at=COALESCE(archived_at, NOW()), updated_at=NOW()
            WHERE community_id=%s AND id=ANY(%s::uuid[])
        """, (tenant, rooms))
        conn.execute("""
            UPDATE channel_members SET removed_at=NOW()
            WHERE community_id=%s AND channel_id=ANY(%s::uuid[]) AND removed_at IS NULL
        """, (tenant, rooms))
    return rooms, digest


class Command(BaseCommand):
    help = "Inventory old Pulse discussions. Applying requires an offline relay and a reviewed dry-run digest."

    def add_arguments(self, parser):
        parser.add_argument("--community-id", type=UUID, required=True)
        parser.add_argument("--apply-digest")

    def handle(self, *args, **options):
        dsn = os.environ.get("PULSE_CUTOVER_RELAY_DSN")
        if not dsn:
            raise CommandError("Supply the operator-only relay connection for this command.")
        host = urlparse(settings.COMMUNITY_CHAT_RELAY_URL).hostname
        plan = options["apply_digest"]
        ids = list(restricted_ids())
        with psycopg.connect(dsn, connect_timeout=5) as conn:
            rooms, digest = secure_rooms(conn, host=host, tenant=options["community_id"],
                                         update_ids=ids, apply_digest=plan)
        self.stdout.write(f"{'Archived' if plan else 'Dry run'}: {len(rooms)} rooms on {host}.")
        for room in rooms:
            self.stdout.write(str(room))
        if rooms and not plan:
            self.stdout.write(f"Review digest: {digest}")
