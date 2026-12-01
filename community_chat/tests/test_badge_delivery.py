"""Daily badge report delivery (02 §8.3, §8.4, §9.2) and its preflight, with a fake Slack client."""

import json
from datetime import date, datetime, timedelta, timezone as dt_timezone
from io import StringIO
from unittest import mock

from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings
from slack_sdk.errors import SlackApiError

from community_chat.tests.badge_rule_support import SETTINGS, make_user
from community_chat.volunteer.badges import daily, delivery, digest
from community_chat.volunteer.badges.recipients import digest_recipients, slack_identity
from community_chat.volunteer.models import BadgeDigestRun
from core.scheduling import runner_failed
from roo.models import CommitteePortfolioMembership, PointsAdmin, StaffDigestDelivery, StaffNotificationSubscription

# 29 Nov 2026 in Melbourne (UTC+11): 07:30, 11:59 and 12:00.
MORNING = datetime(2026, 11, 28, 20, 30, tzinfo=dt_timezone.utc)
BEFORE_NOON = datetime(2026, 11, 29, 0, 59, tzinfo=dt_timezone.utc)
NOON = datetime(2026, 11, 29, 1, 0, tzinfo=dt_timezone.utc)
TODAY = date(2026, 11, 29)
YESTERDAY = date(2026, 11, 28)
ROO = dict(COMMUNITY_CHAT_RELAY_URL="wss://chat.mlai.au", COMMUNITY_CHAT_ROO_SLACK_WORKSPACE_ID="TWORK",
           COMMUNITY_CHAT_ROO_SLACK_USER_ID="UROO")
FLAGS = dict(SETTINGS, **ROO, COMMUNITY_CHAT_BADGES_DAILY_ENABLED=True, COMMUNITY_CHAT_BADGES_AUTO_GRANT_ENABLED=False,
             COMMUNITY_CHAT_FRONTEND_URL="https://chat.example.test", CONTENT_FACTORY_OPS_SLACK_CHANNEL_ID="")


def slack_error(code):
    return SlackApiError(code, {"ok": False, "error": code})


class FakeSlack:
    """auth_test, conversations_open and chat_postMessage, with per-call overrides."""

    def __init__(self, *, identity=None, channel="D0DIRECT", post=None, on_auth=None):
        self.identity = identity or {"ok": True, "team_id": "TWORK", "user_id": "UROO"}
        self.channel = channel
        self.post = post
        self.on_auth = on_auth
        self.posts = []
        self.opened = []

    def auth_test(self):
        if self.on_auth:
            self.on_auth()
        return self.identity

    def conversations_open(self, users):
        self.opened.append(users)
        if isinstance(self.channel, Exception):
            raise self.channel
        return {"ok": True, "channel": {"id": self.channel}}

    def chat_postMessage(self, **kwargs):
        self.posts.append(kwargs)
        if self.post is not None:
            return self.post(kwargs)
        return {"ok": True, "ts": f"1700000000.{len(self.posts):06d}"}


@override_settings(**FLAGS)
class DeliveryTestCase(TestCase):
    def setUp(self):
        cache.delete(daily.LOCK_KEY)
        self.owner = make_user("owner", slack_id="UOWNER", is_superuser=True)
        self.committee = make_user("committee", slack_id="UCOMMITTEE")
        row = PointsAdmin.objects.create(slack_user_id="UCOMMITTEE", user=self.committee, role="committee")
        CommitteePortfolioMembership.objects.create(points_admin=row, portfolio="community")
        patcher = override_settings(BADGE_DIGEST_OWNER_ACCOUNT_IDS={str(self.owner.pk)})
        patcher.enable()
        self.addCleanup(patcher.disable)

    def build(self, local_date=TODAY, now=MORNING):
        run = digest.build_digest(local_date, now=now)
        return run

    def queue(self, local_date=TODAY, now=MORNING):
        return delivery.queue_deliveries(self.build(local_date, now), now)

    def tick(self, client, now=MORNING):
        result = delivery.run_badge_digest_delivery(now, client_factory=lambda: client)
        self.assertFalse(runner_failed(result), result)
        return result

    def rows(self):
        return {row.recipient_id: row for row in StaffDigestDelivery.objects.all()}


class RecipientTests(DeliveryTestCase):
    def test_owner_portfolio_and_opt_ins_minus_mutes(self):
        opted = make_user("opted", slack_id="UOPTED")
        PointsAdmin.objects.create(slack_user_id="UOPTED", user=opted, role="admin")
        StaffNotificationSubscription.objects.create(user=opted, notification="badge_digest", enabled=True,
                                                     source="opt_in")
        found = {r.user_id: (r.source, r.slack_id, r.is_owner) for r in digest_recipients()}
        self.assertEqual(found, {
            self.owner.pk: ("owner", "UOWNER", True),
            self.committee.pk: ("portfolio", "UCOMMITTEE", False),
            opted.pk: ("opt_in", "UOPTED", False),
        })
        StaffNotificationSubscription.objects.filter(user=opted).update(muted_at=MORNING)
        self.assertNotIn(opted.pk, {r.user_id for r in digest_recipients()})

    def test_slack_identity_never_uses_the_placeholder_or_an_email(self):
        self.assertEqual(slack_identity("UOWN", ["UROW"]), "UOWN")
        self.assertEqual(slack_identity("", ["account:123", "UROW"]), "UROW")
        self.assertIsNone(slack_identity("person@example.test", ["account:123"]))
        self.assertIsNone(slack_identity(None, ["not-a-slack-id"]))

    def test_inactive_or_demoted_accounts_drop_out(self):
        PointsAdmin.objects.filter(user=self.committee).update(role="portfolio_lead")
        self.owner.is_active = False
        self.owner.save(update_fields=["is_active"])
        self.assertEqual(digest_recipients(), [])


class QueueTests(DeliveryTestCase):
    def test_rows_for_every_recipient_once_with_the_unreachable_counted(self):
        nobody = make_user("noslack")
        row = PointsAdmin.objects.create(slack_user_id=f"account:{nobody.community_chat_profile_id}", user=nobody,
                                         role="committee")
        CommitteePortfolioMembership.objects.create(points_admin=row, portfolio="community")
        summary = self.queue()
        self.assertEqual((summary["recipients"], summary["reachable"], summary["no_slack_identity"], summary["reason"]),
                         (3, 2, 1, ""))
        rows = self.rows()
        self.assertEqual(rows[self.owner.pk].state, "pending")
        self.assertEqual((rows[nobody.pk].state, rows[nobody.pk].reason), ("skipped", "no_slack_identity"))
        self.assertEqual(rows[self.owner.pk].idempotency_key, f"staff-digest:badges:{self.owner.pk}:2026-11-29")
        run = BadgeDigestRun.objects.get(local_date=TODAY)
        self.assertEqual(run.payload["needs_attention"]["no_slack_identity"], 1)
        _, blocks = digest.render_blocks(run, {"source": "owner"})
        self.assertIn("1 person missed this report because Slack isn’t linked", json.dumps(blocks, ensure_ascii=False))
        again = delivery.queue_deliveries(run, MORNING)
        self.assertTrue(again["already_queued"])
        self.assertEqual(StaffDigestDelivery.objects.count(), 3)

    @override_settings(CONTENT_FACTORY_OPS_SLACK_CHANNEL_ID="C0OPSCHANNEL")
    def test_nobody_reachable_posts_one_ops_line_and_the_job_is_partial(self):
        PointsAdmin.objects.filter(user=self.committee).update(is_active=False)
        self.owner.slack_id = ""
        self.owner.save(update_fields=["slack_id"])
        ops = FakeSlack()
        with mock.patch.object(delivery, "_ops_client", return_value=ops):
            result = daily.run_badge_daily(now=MORNING)
            self.assertEqual(daily.run_badge_daily(now=MORNING + timedelta(minutes=5)), {"status": "already_ran"})
            self.tick(FakeSlack())
        self.assertFalse(runner_failed(result))
        self.assertEqual((result["status"], result["reason"]), ("partial", "no_reachable_recipients"))
        self.assertEqual([post["text"] for post in ops.posts],
                         ["Badge report built but nobody can receive it: no_reachable_recipients"])
        self.assertEqual([(row.state, row.reason) for row in StaffDigestDelivery.objects.all()],
                         [("skipped", "no_slack_identity")])

    def test_an_unreachable_owner_is_its_own_reason(self):
        self.owner.slack_id = ""
        self.owner.save(update_fields=["slack_id"])
        self.assertEqual(self.queue()["reason"], "no_reachable_owner")

    def test_the_daily_job_queues_and_the_runner_catches_up_if_it_did_not(self):
        result = daily.run_badge_daily(now=MORNING)
        self.assertEqual((result["status"], result["delivery"]["reachable"]), ("completed", 2), result)
        self.assertEqual(StaffDigestDelivery.objects.count(), 2)
        StaffDigestDelivery.objects.all().delete()
        run = BadgeDigestRun.objects.get(local_date=TODAY)
        payload = dict(run.payload)
        payload.pop("delivery")
        BadgeDigestRun.objects.filter(pk=run.pk).update(payload=payload)
        client = FakeSlack()
        self.assertEqual(self.tick(client)["sent"], 2)


class SendTests(DeliveryTestCase):
    def test_one_send_per_recipient_per_day_across_three_ticks(self):
        self.queue()
        client = FakeSlack()
        results = [self.tick(client, MORNING + timedelta(minutes=minute)) for minute in range(3)]
        self.assertEqual([r["sent"] for r in results], [2, 0, 0])
        self.assertEqual(results[0]["status"], "completed")
        self.assertEqual(len(client.posts), 2)
        rows = self.rows()
        self.assertEqual({row.state for row in rows.values()}, {"sent"})
        self.assertTrue(all(row.message_ts and row.channel_id == "D0DIRECT" and len(row.payload_sha256) == 64
                            for row in rows.values()))
        for post in client.posts:
            self.assertNotIn("@", json.dumps(post["blocks"]) + post["text"])
            self.assertFalse(post["unfurl_links"] or post["unfurl_media"])
        self.assertEqual(len({post["client_msg_id"] for post in client.posts}), 2)
        owner_post = next(p for p in client.posts if "own the MLAI badge report" in json.dumps(p["blocks"]))
        self.assertTrue(owner_post)

    def test_identity_mismatch_and_a_non_dm_channel_retry(self):
        self.queue()
        result = self.tick(FakeSlack(identity={"ok": True, "team_id": "TWORK", "user_id": "UJOBS"}))
        self.assertEqual((result["status"], result["retry"]), ("partial", 2))
        self.assertEqual({(r.state, r.reason) for r in self.rows().values()}, {("retry", "public_roo_identity_mismatch")})
        StaffDigestDelivery.objects.update(retry_at=MORNING)
        self.tick(FakeSlack(channel="C0CHANNEL"))
        self.assertEqual({(r.state, r.reason, r.attempt_count) for r in self.rows().values()},
                         {("retry", "dm_open_failed", 2)})
        StaffDigestDelivery.objects.update(retry_at=MORNING)
        self.tick(FakeSlack(channel=slack_error("user_not_found")))
        self.assertEqual({r.reason for r in self.rows().values()}, {"dm_open_failed"})
        # Backoff: not due until retry_at.
        retry_at = self.rows()[self.owner.pk].retry_at
        self.assertEqual(retry_at, MORNING + timedelta(minutes=4))
        self.assertEqual(self.tick(FakeSlack())["sent"], 0)

    def test_a_recipient_removed_before_the_send_is_suppressed(self):
        self.queue()
        client = FakeSlack(on_auth=lambda: PointsAdmin.objects.filter(user=self.committee).update(is_active=False))
        result = self.tick(client)
        rows = self.rows()
        self.assertEqual((rows[self.committee.pk].state, rows[self.committee.pk].reason),
                         ("suppressed", "no_longer_recipient"))
        self.assertEqual((result["sent"], result["suppressed"]), (1, 1))
        self.assertEqual(len(client.posts), 1)

    def test_rate_limit_retries_and_an_ambiguous_error_is_never_resent(self):
        self.queue()
        replies = iter([slack_error("ratelimited"), RuntimeError("connection reset")])

        def post(_kwargs):
            raise next(replies)

        client = FakeSlack(post=post)
        result = self.tick(client)
        self.assertEqual((result["retry"], result["unknown"]), (1, 1))
        states = sorted((row.state, row.reason) for row in self.rows().values())
        self.assertEqual(states, [("retry", "slack_rate_limited"), ("unknown", "slack_delivery_unconfirmed")])
        StaffDigestDelivery.objects.filter(state="retry").update(retry_at=MORNING)
        later = FakeSlack()
        self.tick(later)
        self.assertEqual(len(later.posts), 1)
        self.assertEqual(sorted(row.state for row in self.rows().values()), ["sent", "unknown"])

    def test_an_expired_preparing_lease_is_reclaimed_and_a_live_one_is_not(self):
        self.queue()
        StaffDigestDelivery.objects.filter(recipient=self.owner).update(
            state="preparing", attempt_count=1, retry_at=MORNING - timedelta(seconds=1))
        StaffDigestDelivery.objects.filter(recipient=self.committee).update(
            state="preparing", attempt_count=1, retry_at=MORNING + timedelta(minutes=4))
        client = FakeSlack()
        self.assertEqual(self.tick(client)["sent"], 1)
        rows = self.rows()
        self.assertEqual((rows[self.owner.pk].state, rows[self.owner.pk].attempt_count), ("sent", 2))
        self.assertEqual(rows[self.committee.pk].state, "preparing")

    def test_exhausted_rows_end_failed_exhausted(self):
        self.queue()
        StaffDigestDelivery.objects.update(state="retry", attempt_count=delivery.MAX_ATTEMPTS, retry_at=MORNING)
        result = self.tick(FakeSlack())
        self.assertEqual((result["status"], result["failed_exhausted"]), ("partial", 2))
        self.assertEqual({(r.state, r.reason) for r in self.rows().values()}, {("failed_exhausted", "retry_exhausted")})
        # The next report counts them.
        tomorrow = digest.build_digest(TODAY + timedelta(days=1), now=MORNING + timedelta(days=1))
        self.assertEqual(tomorrow.payload["needs_attention"]["deliveries"], {"failed_exhausted": 2})

    def test_yesterdays_rows_go_out_until_noon_then_expire(self):
        self.queue(YESTERDAY, MORNING - timedelta(days=1))
        StaffDigestDelivery.objects.update(state="retry", retry_at=MORNING)
        self.assertEqual(self.tick(FakeSlack(), BEFORE_NOON)["sent"], 2)
        StaffDigestDelivery.objects.update(state="retry", retry_at=MORNING)
        result = self.tick(FakeSlack(), NOON)
        self.assertEqual((result["sent"], result["expired"], result["status"]), (0, 2, "partial"))
        self.assertEqual({(r.state, r.reason) for r in self.rows().values()}, {("failed_exhausted", "day_expired")})

    def test_the_runner_stops_starting_deliveries_within_its_budget(self):
        self.queue()
        clock = [1000.0]

        def slow():
            clock[0] += delivery.BUDGET_SECONDS + 1   # one hung Slack call spends the whole budget

        with mock.patch.object(delivery, "monotonic", side_effect=lambda: clock[0]):
            result = self.tick(FakeSlack(on_auth=slow))
        self.assertEqual((result["sent"], result["deferred"], result["status"]), (1, 1, "partial"))
        self.assertEqual(sorted(row.state for row in self.rows().values()), ["pending", "sent"])

    @override_settings(COMMUNITY_CHAT_ROO_SLACK_USER_ID="")
    def test_without_public_roo_rows_are_skipped(self):
        self.queue()
        client = FakeSlack()
        self.assertEqual(self.tick(client)["skipped"], 2)
        self.assertEqual({r.reason for r in self.rows().values()}, {"public_roo_not_configured"})
        self.assertEqual(client.posts, [])

    @override_settings(COMMUNITY_CHAT_BADGES_DAILY_ENABLED=False)
    def test_off_means_off(self):
        StaffDigestDelivery.objects.create(recipient=self.owner, notification="badge_digest", local_date=TODAY,
                                           idempotency_key="staff-digest:badges:x:2026-11-29")
        client = FakeSlack()
        self.assertEqual(delivery.run_badge_digest_delivery(MORNING, client_factory=lambda: client),
                         {"status": "disabled"})
        self.assertEqual(client.posts, [])


class PreflightTests(DeliveryTestCase):
    def run_preflight(self, client):
        out = StringIO()
        with mock.patch.object(delivery, "_roo_client", return_value=client):
            call_command("badge_digest_preflight", stdout=out)
        return json.loads(out.getvalue())

    def test_counts_only_and_posts_nothing(self):
        nobody = make_user("noslack")
        StaffNotificationSubscription.objects.create(user=nobody, notification="badge_digest", enabled=True,
                                                     source="opt_in")
        PointsAdmin.objects.create(slack_user_id="account:x", user=nobody, role="admin")
        client = FakeSlack()
        report = self.run_preflight(client)
        self.assertEqual(report, {
            "identity": "ok", "recipients": 3, "owners_configured": 1, "owners_eligible": 1,
            "no_slack_identity": 1, "reachable": 2, "dm_open_failed": 0, "owner_reachable": True, "ready": True,
        })
        self.assertEqual(client.posts, [])
        self.assertFalse(StaffDigestDelivery.objects.exists())

    def test_not_ready_on_a_wrong_identity_or_an_unreachable_owner(self):
        wrong = self.run_preflight(FakeSlack(identity={"ok": True, "team_id": "TWORK", "user_id": "UJOBS"}))
        self.assertEqual((wrong["identity"], wrong["reachable"], wrong["ready"]),
                         ("public_roo_identity_mismatch", 0, False))
        closed = self.run_preflight(FakeSlack(channel=slack_error("user_not_found")))
        self.assertEqual((closed["dm_open_failed"], closed["owner_reachable"], closed["ready"]), (2, False, False))
