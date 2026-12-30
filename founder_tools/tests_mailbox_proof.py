"""Only an email code that reached somebody's current address proves their mailbox at a company's domain.

Database-backed, so these run in CI only; tests_mailbox_proof_unit covers the
same rules without a database.
"""
import uuid
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from community_chat.email_codes import email_digest
from community_chat.models import CommunityChatEmailCodeChallenge
from founder_tools.mailbox_proof import mailbox_proven
from founder_tools.models import VibeRaisingCompany, VibeRaisingProfile
from organizations.models import Organization


class MailboxProofTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user(email="owner@founders.example.org", email_verified_at=timezone.now())
        self.org = Organization.objects.create(domain="pawshare.example.test", name="Synthetic")
        profile = VibeRaisingProfile.objects.create(user=self.owner, role="founder")
        VibeRaisingCompany.objects.create(profile=profile, organization=self.org, domain=self.org.domain, name="Synthetic")

    def seed_email(self, email, **fields):
        # Direct fixture write lets these tests model pre-existing proof state.
        get_user_model().objects.filter(pk=self.owner.pk).update(email=email, **fields)
        self.owner.refresh_from_db()

    def prove_mailbox(self, email, *, consumed=True):
        self.seed_email(email)
        CommunityChatEmailCodeChallenge.objects.create(
            user=self.owner, email_digest=email_digest(email), code_digest="b" * 64, client_id="mlai-chat-web",
            installation_id=uuid.uuid4(), origin="https://chat.example.test", platform="web", public_key="c" * 64,
            expires_at=timezone.now() + timedelta(minutes=10), consumed_at=timezone.now() if consumed else None)

    def proven(self, host="brand.example.test"):
        return mailbox_proven(self.owner, self.org, host)

    def test_a_consumed_code_for_the_current_work_address_is_proof(self):
        self.prove_mailbox("founder@brand.example.test", consumed=False)
        self.assertFalse(self.proven())
        self.prove_mailbox("founder@brand.example.test")
        self.assertTrue(self.proven())
        self.assertTrue(self.proven("blog.brand.example.test"))
        self.owner.email_verified_at = None
        self.owner.save(update_fields=["email_verified_at"])
        self.assertFalse(self.proven())

    def test_a_verified_stamp_does_not_follow_an_email_change(self):
        self.prove_mailbox(self.owner.email)
        self.seed_email("ceo@brand.example.test")
        self.assertFalse(self.proven())

    def test_a_code_counts_only_while_the_account_is_unsaved_since_it_was_requested(self):
        # R2-BEB-1: the outbox mails the address the account holds at delivery, not the one typed for the code.
        self.prove_mailbox("ceo@brand.example.test")
        self.assertTrue(self.proven())
        for email in ("elsewhere@gmail.com", "ceo@brand.example.test"):
            self.seed_email(email, updated_at=timezone.now())
        self.assertFalse(self.proven())
        self.prove_mailbox("ceo@brand.example.test")
        self.assertTrue(self.proven())

    def test_a_co_founder_whose_other_company_has_no_website_says_nothing_about_the_domain(self):
        # R2-BEB-3: organisations are single-owner, so a co-founder's company row lives in another organisation.
        self.prove_mailbox("sam@brand.example.test")
        cofounder = get_user_model().objects.create_user(email="jo@brand.example.test", email_verified_at=timezone.now())
        profile = VibeRaisingProfile.objects.create(user=cofounder, role="founder")
        placeholder = Organization.objects.create(domain="startup-12.invalid", name="Synthetic placeholder")
        VibeRaisingCompany.objects.create(profile=profile, organization=placeholder, domain="", name="Synthetic co-founder")
        self.assertTrue(self.proven())
        side = Organization.objects.create(domain="jo-side.example.test", name="Synthetic side project")
        VibeRaisingCompany.objects.create(profile=profile, organization=side, domain=side.domain, name="Synthetic side project")
        self.assertFalse(self.proven())

    def test_a_free_mail_address_proves_nothing(self):
        self.prove_mailbox("founder@gmail.com")
        self.assertFalse(self.proven("gmail.com"))
        self.assertFalse(self.proven("mail.gmail.com"))
