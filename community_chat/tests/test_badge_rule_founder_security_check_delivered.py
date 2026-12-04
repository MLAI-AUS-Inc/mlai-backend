"""Rule ``founder.security_check_delivered`` (``security.scan``)."""

from datetime import timedelta
from uuid import uuid4

from django.test import TestCase, override_settings

from community_chat.tests.badge_rule_support import BASE, SETTINGS, RuleContractCases, badge_rows, live_engine, make_user
from community_chat.volunteer.badges.rules import REGISTRY


def checkout(user, at, **fields):
    from roo.cybertest_models import CybertestCheckout

    values = dict(user=user, binding={}, binding_sha256="0" * 64, handoff_hash="0" * 64, points=10,
                  test_mode=False, status="charged", expires_at=at, audit_id=uuid4(), settled_at=at,
                  delivery_evidence={"report": {"persisted": True}})
    values.update(fields)
    return CybertestCheckout.objects.create(**values)


@override_settings(**SETTINGS)
class SecurityCheckDeliveredRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["founder.security_check_delivered"]

    def create(self, user, at):
        return checkout(user, at).pk

    def test_exclusions(self):
        cases = dict(
            test_mode=dict(test_mode=True), refunded=dict(status="refunded"), quoted=dict(status="quoted"),
            unsettled=dict(settled_at=None), no_audit=dict(audit_id=None),
            not_persisted=dict(delivery_evidence={"report": {"persisted": False}}),
            no_evidence=dict(delivery_evidence=None),
        )
        for name, fields in cases.items():
            with self.subTest(name):
                checkout(make_user(), BASE, **fields)
        parent = checkout(make_user(), BASE - timedelta(days=40))
        checkout(parent.user, BASE, parent_checkout=parent)
        hits, _, _ = self.scan(after=(BASE, None))
        self.assertEqual(hits, [])

    def test_a_started_check_counts(self):
        member = make_user()
        checkout(member, BASE, status="started")
        self.assertEqual([hit.user_id for hit in self.scan()[0]], [member.pk])

    def test_only_the_first_check_counts(self):
        member = make_user()
        checkout(member, BASE)
        checkout(member, BASE + timedelta(days=31))
        self.assertEqual(len(self.scan()[0]), 1)
        self.assertEqual(self.scan(after=(BASE + timedelta(days=1), None))[0], [])

    def test_refund_reverses_the_badge(self):
        from community_chat.volunteer.badges import daily

        member, kept = make_user(), make_user()
        refunded = checkout(member, BASE)
        checkout(kept, BASE + timedelta(minutes=1))
        live_engine(self.rule)
        self.assertEqual(badge_rows("security.scan").filter(status="awarded").count(), 2)
        refunded.status = "refunded"
        refunded.save(update_fields=["status"])
        holders = [(member.pk, "security.scan", None), (kept.pk, "security.scan", None)]
        reversals = self.rule.reversals(holders=holders)
        self.assertEqual([(r.user_id, r.reason_code) for r in reversals], [(member.pk, "refunded")])
        tally = daily._Tally()
        daily.run_reversals(self.rule, now=BASE + timedelta(days=60), tally=tally)
        self.assertEqual(tally.counts["revoked"], 1)
        grant = badge_rows("security.scan").get(actor_id=member.pk)
        self.assertEqual((grant.status, grant.metadata["revoked_reason"]), ("revoked", "refunded"))
        self.assertEqual(badge_rows("security.scan").get(actor_id=kept.pk).status, "awarded")
