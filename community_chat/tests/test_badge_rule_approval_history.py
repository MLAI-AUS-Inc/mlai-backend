"""Rule ``approval_history`` (backfill only): approval-linked badges for past approvals."""

from datetime import timedelta

from django.test import TestCase, override_settings

from community_chat.tests.badge_rule_support import BASE, SETTINGS, UNTIL, RuleContractCases, badge_rows, make_user
from community_chat.volunteer.access import community_id
from community_chat.volunteer.badges import backfill, daily
from community_chat.volunteer.badges.rules import REGISTRY

HUMAN = [{"decision": "approve", "automatic": False, "actor_id": 1}]


def recognition(user, at, *, action="event_recap", status="approved", history=None, community=None):
    from community_chat.volunteer.models import VolunteerRecognition

    return VolunteerRecognition.objects.create(
        community=community or community_id(), user=user, outcome_key=f"{action}:{user.pk}:{at.isoformat()}",
        action_key=action, occurred_at=at, status=status, review_history=HUMAN if history is None else history,
    ).pk


@override_settings(**SETTINGS)
class ApprovalHistoryRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["approval_history"]

    def create(self, user, at):
        return recognition(user, at)

    def test_contract_positive_hit_has_the_right_date(self):
        from community_chat.volunteer.badges.rules.base import local_date

        member = make_user()
        pk = recognition(member, BASE + timedelta(days=4, hours=13, minutes=30))   # 6 Oct in Melbourne
        hits, cursor, more = self.scan()
        self.assertEqual(local_date(hits[0].became_true_at).isoformat(), "2026-10-06")
        self.assertEqual((cursor[1], more), (self.rule.pk_field.to_python(pk), False))
        self.assertEqual([(hit.user_id, hit.badge_id, hit.recognition_id, hit.propose) for hit in hits],
                         [(member.pk, "content.recap", pk, False)])
        self.assertEqual(hits[0].evidence_ref, f"volunteer.recognition:{pk}")

    def test_contract_live_rerun_writes_nothing(self):
        """Backfill only: the daily job never runs it, and a second apply of the plan writes nothing."""
        self.assertNotIn(self.rule, daily.ordered_rules())
        member = make_user()
        recognition(member, BASE)
        reviewer = make_user("reviewer", is_superuser=True)
        with backfill.read_only():
            plan, _, _ = backfill.build_plan([self.rule], until=UNTIL)
        data = backfill.canonical_bytes(plan)
        first = backfill.apply_plan(data, sha256=backfill.sha256_hex(data), reviewer_id=reviewer.pk)
        again = backfill.apply_plan(data, sha256=backfill.sha256_hex(data), reviewer_id=reviewer.pk)
        self.assertEqual((first["created"], again["created"], again["exists"]), (1, 0, 1))
        self.assertEqual(badge_rows("content.recap").count(), 1)

    def test_every_linked_action_maps_to_its_badge(self):
        from community_chat.volunteer.badges.approval_links import APPROVAL_LINKS

        members = {}
        for index, action in enumerate(sorted(APPROVAL_LINKS)):
            members[action] = make_user()
            history = [{"decision": "approve", "automatic": False, "website_fix_merged": True}]
            recognition(members[action], BASE + timedelta(minutes=index), action=action, history=history)
        hits = {hit.user_id: hit for hit in self.scan()[0]}
        for action, member in members.items():
            self.assertEqual(hits[member.pk].badge_id, APPROVAL_LINKS[action], action)
            self.assertFalse(hits[member.pk].propose, action)

    def test_exclusions(self):
        recognition(make_user(), BASE, status="pending")
        recognition(make_user(), BASE, status="reversed")
        recognition(make_user(), BASE, action="introduce_yourself")
        recognition(make_user(), BASE, action="boost_startup")
        recognition(make_user(), BASE, history=[{"decision": "approve", "automatic": True}])
        recognition(make_user(), BASE, community="another-community")
        self.assertEqual(self.scan()[0], [])

    def test_fix_bug_without_the_tick_is_a_proposal(self):
        past, ticked, unticked = make_user(), make_user(), make_user()
        recognition(past, BASE, action="fix_bug")
        recognition(ticked, BASE + timedelta(minutes=1), action="fix_bug",
                    history=[{"decision": "approve", "automatic": False, "website_fix_merged": True}])
        recognition(unticked, BASE + timedelta(minutes=2), action="fix_bug",
                    history=[{"decision": "approve", "automatic": False, "website_fix_merged": False}])
        hits = {hit.user_id: hit.propose for hit in self.scan()[0]}
        self.assertEqual(hits, {past.pk: True, ticked.pk: False, unticked.pk: True})

    def test_latest_approval_controls_whether_human_review_is_evidenced(self):
        human, auto = HUMAN[0], {"decision": "approve", "automatic": True}
        expected = set()
        for history, qualifies in (
            ([], False), ({"decision": "approve"}, False), (["unstructured", None], False),
            ([{"decision": "approve"}], False), ([{"decision": "approve", "actor_id": "32"}], True),
            ([auto, human, {"decision": "note"}], True), ([human, auto], False),
            ([{"decision": "approve", "automatic": "false"}], False),
        ):
            pk = recognition(make_user(), BASE, history=history)
            if qualifies:
                expected.add(pk)
        self.assertEqual({hit.recognition_id for hit in self.scan()[0]}, expected)
