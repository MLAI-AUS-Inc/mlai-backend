"""Rule ``founder.pulse_document_uploaded`` (``pulse.docs``)."""


from django.test import TestCase, override_settings

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import (
    BASE, SETTINGS, RuleContractCases, make_user,
)
from community_chat.volunteer.badges.rules import REGISTRY


@override_settings(**SETTINGS)
class PulseDocumentUploadedRuleTests(RuleContractCases, TestCase):
    rule = REGISTRY["founder.pulse_document_uploaded"]
    query_budget = 6

    def create(self, user, at):
        return f.manual_document(user, at).pk

    def test_failed_and_unsupported_documents_never_count(self):
        f.manual_document(make_user(), BASE, status="error")
        f.manual_document(make_user(), BASE, status="unsupported")
        self.assertEqual(self.scan()[0], [])

    def test_a_pending_document_counts(self):
        member = make_user()
        f.manual_document(member, BASE, status="pending")
        self.assertEqual([hit.user_id for hit in self.scan()[0]], [member.pk])
