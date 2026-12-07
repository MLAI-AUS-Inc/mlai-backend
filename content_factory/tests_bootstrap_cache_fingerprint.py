from django.test import TestCase

from content_factory.models import OrganizationContentConfig
from content_factory.vibe_marketing_views import (
    _BOOTSTRAP_CACHE_DEFAULT_SECONDS,
    _bootstrap_state_fingerprint,
)
from organizations.models import Organization
from workflow_runs.models import ContentFactoryApprovalState, ContentFactoryRun, ContentFactoryRunStatus


class BootstrapRunStateFingerprintTests(TestCase):
    """The longer cache stays correct because run state changes still change the key."""

    def setUp(self):
        self.organization = Organization.objects.create(name="MLAI", domain="mlai.au")
        self.config = OrganizationContentConfig.objects.create(organization=self.organization)
        self.run = ContentFactoryRun.objects.create(
            run_id="run-fingerprint", workflow="article_generation", domain="mlai.au",
            status=ContentFactoryRunStatus.RUNNING,
        )

    def fingerprint(self):
        return _bootstrap_state_fingerprint(self.organization, None, self.config)

    def test_default_ttl_is_long_enough_to_be_hit(self):
        self.assertEqual(_BOOTSTRAP_CACHE_DEFAULT_SECONDS, 300)

    def test_progress_writes_keep_the_key(self):
        before = self.fingerprint()
        ContentFactoryRun.objects.filter(pk=self.run.pk).update(current_step="drafting", result={"progress": 1})
        self.assertEqual(self.fingerprint(), before)

    def test_status_change_changes_the_key(self):
        before = self.fingerprint()
        ContentFactoryRun.objects.filter(pk=self.run.pk).update(status=ContentFactoryRunStatus.COMPLETED)
        self.assertNotEqual(self.fingerprint(), before)

    def test_approval_and_resume_changes_change_the_key(self):
        before = self.fingerprint()
        ContentFactoryRun.objects.filter(pk=self.run.pk).update(approval_state=ContentFactoryApprovalState.APPROVAL_REQUIRED)
        pending = self.fingerprint()
        self.assertNotEqual(pending, before)
        ContentFactoryRun.objects.filter(pk=self.run.pk).update(resume_available=True)
        self.assertNotEqual(self.fingerprint(), pending)
