"""Company mapping acceptance; disposable database only."""
import base64
import hashlib
import secrets
import uuid
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError
from django.utils import timezone
from community_chat.models import CommunityChatAccountSession
from core.models import User
from founder_tools import membership
from founder_tools.models import StartupMembership, VibeRaisingProfile, VibeRaisingCompany
from organizations.models import Organization
from roo import cybertest_checkout as checkout
from roo import cybertest_entry_views as views
from roo.cybertest_models import CybertestCheckout, CybertestCompanyBinding
from roo.cybertest_entry_views import workspace_for_company
from roo.cybertest_entry import EntryAuthority, EntryError
from roo.cybertest_policy import CheckoutError
from roo.test_cybertest_delivery import basic
from roo.test_cybertest_entry import Cache

class CompanyBindingTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='binding@example.invalid')
        self.profile = VibeRaisingProfile.objects.create(user=self.user)
        self.company = VibeRaisingCompany.objects.create(profile=self.profile, name='Binding test')
        self.workspace = uuid.uuid4()

    def create(self, **kwargs):
        return CybertestCompanyBinding.objects.create(company=self.company,
            created_by=self.user, workspace_id=self.workspace, **kwargs)

    @override_settings(CYBERTEST_PERSISTENT_BINDINGS_ENABLED=True)
    def test_inactive_and_missing_mapping_are_denied(self):
        with self.assertRaises(EntryError): workspace_for_company(self.company)
        row = self.create()
        self.assertFalse(row.is_active)
        with self.assertRaises(EntryError): workspace_for_company(self.company)

    @override_settings(CYBERTEST_PERSISTENT_BINDINGS_ENABLED=True,
        CYBERTEST_LOCAL_COMPANY_WORKSPACES={})
    def test_verified_mapping_survives_reload_and_revocation(self):
        row = self.create(is_active=True, verified_at=timezone.now())
        self.assertEqual(workspace_for_company(self.company), str(row.workspace_id))
        CybertestCompanyBinding.objects.filter(pk=row.pk).update(is_active=False)
        with self.assertRaises(EntryError): workspace_for_company(self.company)

    def test_database_rejects_activation_without_verification(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.create(is_active=True)

    def test_mapping_identity_is_unique_and_provenance_protected(self):
        self.create()
        with self.assertRaises(IntegrityError), transaction.atomic(): self.create()
        other = VibeRaisingCompany.objects.create(profile=self.profile, name='Other')
        with self.assertRaises(IntegrityError), transaction.atomic():
            CybertestCompanyBinding.objects.create(company=other,
                created_by=self.user, workspace_id=self.workspace)
        with self.assertRaises(ProtectedError): self.company.delete()
        with self.assertRaises(ProtectedError): self.user.delete()

    @override_settings(DEBUG=False, CYBERTEST_PERSISTENT_BINDINGS_ENABLED=False,
        CYBERTEST_ENTRY_LOCAL_ENABLED=True)
    def test_fixture_mapping_cannot_be_used_outside_debug(self):
        with override_settings(CYBERTEST_LOCAL_COMPANY_WORKSPACES={str(self.company.pk): str(self.workspace)}):
            with self.assertRaises(EntryError): workspace_for_company(self.company)

    @override_settings(DEBUG=True, CYBERTEST_ENTRY_LOCAL_ENABLED=True,
        CYBERTEST_PERSISTENT_BINDINGS_ENABLED=False)
    def test_local_fixture_remains_explicit(self):
        with override_settings(CYBERTEST_LOCAL_COMPANY_WORKSPACES={str(self.company.pk): str(self.workspace)}):
            self.assertEqual(workspace_for_company(self.company), str(self.workspace))

    @override_settings(DEBUG=True, CYBERTEST_ENTRY_LOCAL_ENABLED=True,
        CYBERTEST_PERSISTENT_BINDINGS_ENABLED=True)
    def test_persistent_mode_never_falls_back_to_fixture(self):
        with override_settings(CYBERTEST_LOCAL_COMPANY_WORKSPACES={str(self.company.pk): str(self.workspace)}):
            with self.assertRaises(EntryError): workspace_for_company(self.company)

    @override_settings(CYBERTEST_PERSISTENT_BINDINGS_ENABLED=True,
        CYBERTEST_ENTRY_PRODUCTION_ENABLED=True, CYBERTEST_PRODUCTION_ALL_COMPANIES=True)
    def test_general_access_creates_one_company_owned_binding_and_never_reactivates(self):
        first = workspace_for_company(self.company)
        self.assertEqual(workspace_for_company(self.company), first)
        row = CybertestCompanyBinding.objects.get(company=self.company)
        self.assertEqual(row.created_by, self.user)
        self.assertTrue(row.is_active)
        self.assertIsNotNone(row.verified_at)
        other = VibeRaisingCompany.objects.create(profile=self.profile, name='Separate company')
        self.assertNotEqual(workspace_for_company(other), first)
        row.is_active = False
        row.save(update_fields=['is_active'])
        with self.assertRaises(EntryError): workspace_for_company(self.company)
        row.refresh_from_db()
        self.assertFalse(row.is_active)

    @override_settings(CYBERTEST_PERSISTENT_BINDINGS_ENABLED=True,
        CYBERTEST_ENTRY_PRODUCTION_ENABLED=True, CYBERTEST_PRODUCTION_ALL_COMPANIES=True)
    def test_general_access_never_replaces_existing_pending_binding(self):
        row = self.create()
        with self.assertRaises(EntryError): workspace_for_company(self.company)
        row.refresh_from_db()
        self.assertFalse(row.is_active)
        self.assertEqual(row.workspace_id, self.workspace)


@override_settings(
    CYBERTEST_ENTRY_PRODUCTION_ENABLED=True, CYBERTEST_PRODUCTION_ALL_COMPANIES=True,
    CYBERTEST_PERSISTENT_BINDINGS_ENABLED=True, CYBERTEST_BILLING_MODE='test',
    CYBERTEST_PHASED_SCANS_ENABLED=True, CYBERTEST_MEMBER_READ_ENABLED=True)
class TeammateAccessTests(TestCase):
    """Saved memberships decide who may open another founder's security checks."""

    def setUp(self):
        for name in ('local_origin', 'require_community_access'):
            self.enterContext(patch.object(views, name))
        self.owner, self.teammate, self.outsider = (
            User.objects.create_user(email=f'{name}@shared.example.invalid') for name in ('owner', 'teammate', 'outsider'))
        self.company = VibeRaisingCompany.objects.create(
            name='Shared', profile=VibeRaisingProfile.objects.create(user=self.owner),
            organization=Organization.objects.create(name='Shared', domain='shared.example.invalid'),
            membership_policy=VibeRaisingCompany.SHARED_ACCESS)
        for person in (self.owner, self.teammate):
            membership.admit(self.company, person, source='request', actor=self.owner)

    def session(self, user):
        later = timezone.now() + timedelta(hours=2)
        return str(CommunityChatAccountSession.objects.create(
            user=user, public_key=secrets.token_hex(32), installation_id=uuid.uuid4(), client_id='mlai-chat-web',
            origin='https://chat.mlai.au', platform='web', access_token_hash=secrets.token_hex(32),
            refresh_token_hash=secrets.token_hex(32), auth_version=user.auth_version,
            access_expires_at=later, expires_at=later).pk)

    def enter(self, user):
        return views.authorize(self.session(user), str(self.company.pk))

    def refused(self, user, code='COMPANY_UNAVAILABLE'):
        with self.assertRaises(EntryError) as denied:
            self.enter(user)
        self.assertEqual(denied.exception.code, code)

    def test_teammate_reads_the_workspace_that_the_owner_set_up(self):
        self.refused(self.teammate, 'COMPANY_UNMAPPED')
        self.assertFalse(CybertestCompanyBinding.objects.exists())
        self.assertFalse(views.dashboard_security_companies(self.teammate, [self.company]))
        owner = self.enter(self.owner)
        self.assertEqual((owner['role'], owner['workspace_provisioning']), ('owner', True))
        reader = self.enter(self.teammate)
        self.assertEqual((reader['role'], reader['workspace_id']), ('reader', owner['workspace_id']))
        self.assertNotIn('workspace_provisioning', reader)
        self.assertEqual(views.dashboard_security_companies(self.teammate, [self.company]), {self.company.pk})

    def test_founder_of_another_startup_is_always_refused(self):
        self.enter(self.owner)
        other = VibeRaisingCompany.objects.create(
            name='Other', profile=VibeRaisingProfile.objects.create(user=self.outsider))
        self.assertEqual(views.authorize(self.session(self.outsider), str(other.pk))['role'], 'owner')
        self.refused(self.outsider)
        self.assertEqual(
            views.dashboard_security_companies(self.outsider, [self.company, other]), {other.pk})

    def test_removed_teammate_is_refused_on_the_next_request(self):
        self.enter(self.owner)
        authority, verifier, state = EntryAuthority(Cache(), views.authorize), 'v' * 43, 's' * 43
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
        code = authority.issue(
            self.session(self.teammate), str(self.teammate.pk), str(self.company.pk), state, challenge)
        grant = authority.exchange(code, state, verifier)['grant']
        self.assertEqual(authority.inspect(grant)['role'], 'reader')
        StartupMembership.objects.filter(user=self.teammate).update(removed_at=timezone.now())
        with self.assertRaises(EntryError) as denied:
            authority.inspect(grant)
        self.assertEqual(denied.exception.code, 'COMPANY_UNAVAILABLE')

    def test_closed_startup_and_switched_off_reading_refuse_a_teammate(self):
        self.enter(self.owner)
        with self.settings(CYBERTEST_MEMBER_READ_ENABLED=False):
            self.refused(self.teammate)
        self.assertEqual(self.enter(self.teammate)['role'], 'reader')
        VibeRaisingCompany.objects.filter(pk=self.company.pk).update(closed_at=timezone.now())
        self.refused(self.teammate)

    def test_teammate_never_gets_a_price(self):
        workspace = self.enter(self.owner)['workspace_id']

        def quote(payer):
            return checkout.create_quote(uuid.uuid4(), secrets.token_urlsafe(32), {
                'github_actor_id': '123', 'repository_id': '456', 'workspace_id': workspace,
                'repository': 'fixture/project', 'scope': 'all', 'mlai_user_id': str(payer.pk),
                'mlai_company_id': str(self.company.pk),
                'purchase': {**basic(), 'commitSha': 'c' * 40, 'sourceManifestSha256': 'd' * 64}})

        with self.assertRaises(CheckoutError) as denied:
            quote(self.teammate)
        self.assertEqual(denied.exception.code, 'OWNER_REQUIRED')
        self.assertFalse(CybertestCheckout.objects.exists())
        self.assertEqual(quote(self.owner)['status'], 'quoted')
