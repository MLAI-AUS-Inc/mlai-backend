"""Only an unambiguous, current request can resume after an owner's approval."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

from django.core.cache import cache
from django.db import connection as database
from django.test import TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.utils import timezone

from content_factory.github_webhook import process_github_event
from content_factory.models import OrganizationContentConfig
from content_factory.website_models import WebsiteConnection
from integrations.models import GitHubInstallation
from integrations.services import github_callback_reasons as reasons
from integrations.services import github_owner_requests as owners
from website_adapter import access, inventory, repositories, trips
from website_adapter.models import WebsiteJob
from website_adapter.tests.support import App, GitHub, founder, startup
from website_adapter.tests.test_connecting import ON


class _Owner:
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = founder()
        self.company = startup(self.user, "banksia.example")
        self.org = self.company.organization
        self.app, self.github = App(self.user, self.company), GitHub()
        self.github.site("ada/website", 77)
        self.event = {
            "action": "added", "installation": {"id": 123, "account": {"login": "ada"}},
            "requester": {"id": 801, "login": "ada-codes"},
            "repositories_added": [{"id": 77, "full_name": "ada/website"}],
        }

    def ask(self, *, reconnect=True):
        if reconnect:
            self.assertEqual(self.app.connect(self.github), reasons.CONNECTED)
            WebsiteConnection.objects.filter(organization=self.org).update(state="revoked")
        self.assertEqual(self.app.connect(self.github, setup_action="request"), reasons.OWNER_APPROVAL_REQUESTED)
        self.event["installation"]["updated_at"] = timezone.now().isoformat()
        return trips.current(self.org, self.user)

    def approve(self, event_type="installation_repositories"):
        with self.github:
            return process_github_event(event_type, self.event)["owner_requests_connected"]


@override_settings(**ON)
class OwnerApprovalTests(_Owner, TestCase):
    def test_verified_reconnect_grant_is_checked_once_and_remains_private(self):
        attempt = self.ask()
        self.assertTrue(attempt["approval"]["automaticPickup"])
        self.assertEqual(self.approve(), 1)
        self.assertEqual(self.approve(), 0)
        self.assertEqual(trips.last(self.org, self.user), "")
        self.assertEqual(WebsiteConnection.objects.get().state, "connected")
        self.assertEqual(list(WebsiteJob.objects.values_list("kind", flat=True)), ["connect"])
        self.assertFalse(any(method != "GET" and not url.endswith(("/access_token", "/access_tokens"))
                             for method, url in self.github.asked))

    def test_owner_installation_created_must_match_the_whole_original_scope(self):
        self.ask()
        self.event.update(action="created", repositories=self.event.pop("repositories_added"))
        self.assertEqual(self.approve("installation"), 1)

    def test_a_missing_requester_or_a_direct_installation_never_connects(self):
        self.ask()
        for requester in (None, {}, {"login": "ada-codes"}, {"id": 999, "login": "ada-codes"}):
            self.event["requester"] = requester
            self.assertEqual(self.approve(), 0)
        self.assertEqual(WebsiteConnection.objects.get().state, "revoked")

    def test_different_organisation_or_installation_cannot_continue(self):
        self.ask()
        self.event["installation"]["account"]["login"] = "another"
        self.assertEqual(self.approve(), 0)
        self.event["installation"].update(id=456, account={"login": "ada"})
        self.assertEqual(self.approve(), 0)
        self.assertEqual(WebsiteConnection.objects.get().state, "revoked")

    def test_a_changed_scope_disables_pickup_without_replacing_the_active_request(self):
        attempt = self.ask()
        self.event["repositories_added"].append({"id": 100, "full_name": "ada/another"})
        self.assertEqual(self.approve(), 0)
        current = trips.current(self.org, self.user)
        self.assertEqual(current["attemptId"], attempt["attemptId"])
        self.assertFalse(current["approval"]["automaticPickup"])
        self.assertEqual(WebsiteConnection.objects.get().state, "revoked")
        self.assertEqual(GitHubInstallation.objects.get().github_user_name, "ada-codes")

    def test_archived_scope_is_never_automatically_restored(self):
        self.ask()
        self.github.repositories[0]["archived"] = True
        self.assertEqual(self.approve(), 0)
        self.assertEqual(WebsiteConnection.objects.get().state, "revoked")

    def test_recheck_handles_provider_errors_and_preserves_the_current_grant(self):
        self.ask()
        before = GitHubInstallation.objects.get().github_user_token_encrypted
        self.github.away = True
        self.assertEqual(self.approve(), 0)
        self.assertEqual(GitHubInstallation.objects.get().github_user_token_encrypted, before)
        self.assertFalse(trips.current(self.org, self.user)["approval"]["automaticPickup"])

    def test_approval_after_a_stop_or_new_visit_cannot_resurrect_the_attempt(self):
        attempt = self.ask()
        trips.stop(self.org, self.user, attempt["attemptId"], self.company.pk)
        self.assertEqual(self.approve(), 0)
        self.app.to_github()
        self.assertEqual(self.approve(), 0)
        self.assertEqual(WebsiteConnection.objects.get().state, "revoked")

    def test_previous_delivery_and_thirty_day_boundary_do_not_count(self):
        self.ask()
        self.event["installation"]["updated_at"] = (timezone.now() - timedelta(minutes=1)).isoformat()
        self.assertEqual(self.approve(), 0)
        now = timezone.now() + timedelta(days=30)
        self.event["installation"]["updated_at"] = now.isoformat()
        with patch("django.utils.timezone.now", return_value=now):
            self.assertEqual(self.approve(), 0)
            self.assertEqual(trips.current(self.org, self.user)["phase"], "expired")

    def test_earlier_delivery_in_the_same_second_cannot_resume_a_newer_request(self):
        attempt = self.ask()
        since = owners._moment(attempt["approval"]["since"])
        self.event["installation"]["updated_at"] = (since - timedelta(microseconds=1)).isoformat()
        self.assertEqual(self.approve(), 0)
        self.assertEqual(WebsiteConnection.objects.get().state, "revoked")

    def test_deactivation_during_provider_check_cannot_resume_work(self):
        self.ask()
        saved = inventory.saved

        def deactivate(*args, **kwargs):
            result = saved(*args, **kwargs)
            type(self.user).objects.filter(pk=self.user.pk).update(is_active=False)
            return result

        with patch.object(inventory, "saved", side_effect=deactivate):
            self.assertEqual(self.approve(), 0)
        self.assertFalse(trips.current(self.org, self.user))
        self.assertEqual(WebsiteConnection.objects.get().state, "revoked")

    def test_user_who_left_cannot_recover_personal_wait_or_restore_the_site(self):
        self.ask()
        self.company.closed_at = timezone.now()
        self.company.save(update_fields=["closed_at"])
        self.assertEqual(trips.current(self.org, self.user), {})
        self.assertEqual(self.approve(), 0)
        self.assertEqual(WebsiteConnection.objects.get().state, "revoked")

    def test_new_owner_request_has_manual_recovery_even_when_pickup_is_off(self):
        with override_settings(ARTICLES_GITHUB_OWNER_APPROVAL_PICKUP_ENABLED=False):
            attempt = self.ask(reconnect=False)
            self.assertFalse(attempt["approval"]["automaticPickup"])
            self.assertEqual(self.approve(), 0)
            self.assertFalse(any(url.endswith("/access_token") for _, url in self.github.asked))
            self.assertEqual(owners.owner_link(), "https://github.com/apps/mlai-tools/installations/new")
            self.assertFalse(WebsiteJob.objects.exists())

    def test_first_install_cannot_assume_a_scope_from_the_event(self):
        attempt = self.ask(reconnect=False)
        self.assertEqual(attempt["githubUserId"], "801")
        self.assertFalse(attempt["approval"]["automaticPickup"])
        self.assertEqual(self.approve(), 0)
        self.assertFalse(WebsiteConnection.objects.exists())
        self.assertFalse(WebsiteJob.objects.exists())

    def test_manual_selection_during_read_cannot_be_overwritten_by_old_approval(self):
        attempt = self.ask()

        def manual(*args, **kwargs):
            repositories.refresh(self.org, self.user, attempt["attemptId"], self.company.pk)
            return access.Key("temporary-read", 3600)

        with patch.object(access, "key_for", side_effect=manual):
            self.assertEqual(self.approve(), 0)
        self.assertEqual(trips.current(self.org, self.user)["phase"], "choose_project")
        self.assertEqual(WebsiteConnection.objects.get().state, "revoked")

    def test_later_owner_scope_change_can_stop_a_claimed_delivery_before_binding(self):
        self.ask()

        def changed(*args, **kwargs):
            self.event["repositories_added"].append({"id": 99, "full_name": "ada/other"})
            self.assertEqual(owners.pick_up("installation_repositories", self.event), 0)
            return access.Key("temporary-read", 3600)

        with patch.object(access, "key_for", side_effect=changed):
            self.assertEqual(self.approve(), 0)
        self.assertFalse(trips.current(self.org, self.user)["approval"]["automaticPickup"])
        self.assertEqual(WebsiteConnection.objects.get().state, "revoked")

    def test_claiming_a_delivery_is_not_a_substitute_for_the_right_to_read(self):
        self.ask()
        with patch("website_adapter.access.key_for", side_effect=access.NoAccess("denied")):
            self.assertEqual(self.approve(), 0)
        self.assertEqual(self.approve(), 0)
        self.assertEqual(WebsiteConnection.objects.get().state, "revoked")

    def test_pickup_never_claims_a_matching_request_twice_after_an_inconclusive_result(self):
        self.ask()
        with patch("website_adapter.back_from_github.came_back", return_value=reasons.UNAVAILABLE) as bind:
            self.assertEqual(self.approve(), 0)
            self.assertEqual(self.approve(), 0)
            bind.assert_called_once()

    def test_legacy_wait_is_visible_only_to_the_requester_and_never_auto_binds(self):
        owners.record_request(organization=self.org, user_id=self.user.pk, company_id=self.company.pk,
                              github_logins=["ada-codes"])
        config = OrganizationContentConfig.objects.get(organization=self.org)
        self.assertEqual(owners.wait_status(config, user=self.user)["state"], "waiting")
        self.assertIsNone(owners.wait_status(config, user=founder("other")))
        self.assertEqual(self.approve(), 0)
        self.assertFalse(WebsiteConnection.objects.exists())

    def test_pending_limit_has_manual_fallback_and_no_automatic_job(self):
        self.ask()
        with patch.object(owners, "MAX_PENDING", 0):
            self.assertEqual(self.approve(), 0)
        original = trips.current(self.org, self.user)
        with self.github:
            repositories.refresh(self.org, self.user, original["attemptId"], self.company.pk)
        self.assertEqual(WebsiteConnection.objects.get().state, "revoked")
        self.assertEqual(trips.current(self.org, self.user)["phase"], "choose_project")


@override_settings(**ON)
class ConcurrentApprovals(_Owner, TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_no_key_update")
    def test_two_verified_deliveries_claim_one_current_request(self):
        self.ask()
        ready = Barrier(2, timeout=20)

        def approve(_):
            try:
                return owners.pick_up("installation_repositories", self.event)
            finally:
                database.close()

        with self.github:
            found = inventory.saved(self.user, expected_id="801")

            def checked(*args, **kwargs):
                ready.wait()
                return found

            with patch.object(inventory, "saved", side_effect=checked), ThreadPoolExecutor(max_workers=2) as threads:
                self.assertCountEqual(threads.map(approve, range(2)), [1, 0])
        self.assertEqual(WebsiteConnection.objects.get().state, "connected")
        self.assertEqual(list(WebsiteJob.objects.values_list("kind", flat=True)), ["connect"])
