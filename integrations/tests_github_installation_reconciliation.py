"""
Staleness detection for the founder GitHub installation registry.

A founder who uninstalls the GitHub App leaves a GitHubInstallation row that
lists no repos. The reconciliation sweep must prune installations GitHub
confirms are gone, tell the websites that were connected through them, never
touch live/inconclusive ones, never mass-delete when the configured App is not
the one that minted the rows, and throttle itself.
"""
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from integrations.models import GitHubInstallation
from integrations.services import github_installations as gh
from integrations.services.github_app import (
    INSTALLATION_DEAD,
    INSTALLATION_LIVE,
    INSTALLATION_UNKNOWN,
)

User = get_user_model()

# The live installation GitHub confirms the configured App owns; used as the
# ownership anchor so the sweep's anti-mass-delete breaker permits pruning.
LIVE_ID = "140813074"


def _liveness_by_id(mapping, default=INSTALLATION_UNKNOWN):
    def _fake(installation_id):
        return mapping.get(str(installation_id), default)

    return _fake


def _make_install(user, installation_id, *, account_login="drsamdonegan", age_days=10, checked_at=None):
    inst = gh.upsert_github_installation(
        user=user, installation_id=installation_id, account_login=account_login,
    )
    # created_at is auto_now_add; push it into the past via queryset update so
    # the row clears the min-age filter. .update() bypasses auto_now_add.
    GitHubInstallation.objects.filter(pk=inst.pk).update(
        created_at=timezone.now() - timedelta(days=age_days),
        liveness_checked_at=checked_at,
    )
    inst.refresh_from_db()
    return inst


@override_settings()
class GitHubInstallationSweepTests(TestCase):
    def setUp(self):
        self.founder = User.objects.create_user(email="founder@x.co", slack_id="U_F")

    @mock.patch.object(gh, "github_app_credentials_configured", return_value=True)
    def test_stale_installation_is_pruned(self, _cfg):
        _make_install(self.founder, LIVE_ID)  # ownership anchor, stays
        _make_install(self.founder, "114549385")  # stale, pruned
        liveness = _liveness_by_id({LIVE_ID: INSTALLATION_LIVE, "114549385": INSTALLATION_DEAD})
        with mock.patch.object(gh, "probe_installation_liveness", liveness), \
                mock.patch("website_adapter.heard_from_github") as told, \
                mock.patch.object(gh, "list_app_installation_ids", return_value={LIVE_ID}):
            summary = gh.run_github_installation_reconciliation_sweep()
        self.assertEqual(summary["pruned"], 1)
        # As if GitHub had said so itself: the websites behind it are not ours to change any more.
        told.assert_called_once_with("installation", {"action": "deleted", "installation": {"id": "114549385"}})
        self.assertEqual(summary["live"], 1)
        self.assertFalse(GitHubInstallation.objects.filter(installation_id="114549385").exists())
        self.assertTrue(GitHubInstallation.objects.filter(installation_id=LIVE_ID).exists())

    @mock.patch.object(gh, "github_app_credentials_configured", return_value=True)
    def test_live_installation_survives_and_is_stamped(self, _cfg):
        inst = _make_install(self.founder, LIVE_ID)
        self.assertIsNone(inst.liveness_checked_at)
        owns = mock.Mock()
        with mock.patch.object(gh, "probe_installation_liveness", return_value=INSTALLATION_LIVE), \
                mock.patch.object(gh, "list_app_installation_ids", owns):
            summary = gh.run_github_installation_reconciliation_sweep()
        self.assertEqual(summary["live"], 1)
        self.assertEqual(summary["pruned"], 0)
        owns.assert_not_called()  # ownership check only runs when there are dead rows
        inst.refresh_from_db()
        self.assertIsNotNone(inst.liveness_checked_at)

    @mock.patch.object(gh, "github_app_credentials_configured", return_value=True)
    def test_unknown_installation_is_kept_and_stamped(self, _cfg):
        # A suspended installation / transient 5xx / network blip is inconclusive
        # and must never be deleted.
        inst = _make_install(self.founder, "555")
        with mock.patch.object(gh, "probe_installation_liveness", return_value=INSTALLATION_UNKNOWN):
            summary = gh.run_github_installation_reconciliation_sweep()
        self.assertEqual(summary["unknown"], 1)
        self.assertEqual(summary["pruned"], 0)
        self.assertTrue(GitHubInstallation.objects.filter(installation_id="555").exists())
        inst.refresh_from_db()
        self.assertIsNotNone(inst.liveness_checked_at)

    @mock.patch.object(gh, "github_app_credentials_configured", return_value=True)
    def test_expired_user_grant_keeps_live_app_and_never_falls_back_to_app_inventory(self, _cfg):
        inst = _make_install(self.founder, LIVE_ID)
        GitHubInstallation.objects.filter(pk=inst.pk).update(
            github_user_name="founder", github_user_token_encrypted="synthetic-expired",
            github_token_expires_at=timezone.now() - timedelta(minutes=3))
        with mock.patch.object(gh, "probe_installation_liveness", return_value=INSTALLATION_LIVE), \
                mock.patch("integrations.http_client.request") as request, \
                mock.patch("website_adapter.heard_from_github") as revoked:
            self.assertEqual(gh.run_github_installation_reconciliation_sweep()["live"], 1)
            self.assertEqual(gh.list_user_repos(self.founder), [])
            request.assert_not_called()
            revoked.assert_not_called()
        inst.refresh_from_db()
        self.assertEqual(inst.github_user_name, "founder")
        self.assertIsNotNone(inst.liveness_checked_at)

    @mock.patch.object(gh, "github_app_credentials_configured", return_value=True)
    def test_fresh_installation_is_not_probed(self, _cfg):
        # created today (< min age) — protects a just-authorized install from a
        # propagation-race false-dead.
        _make_install(self.founder, "999", age_days=0)
        probe = mock.Mock(return_value=INSTALLATION_DEAD)
        with mock.patch.object(gh, "probe_installation_liveness", probe):
            summary = gh.run_github_installation_reconciliation_sweep()
        probe.assert_not_called()
        self.assertEqual(summary["checked"], 0)
        self.assertTrue(GitHubInstallation.objects.filter(installation_id="999").exists())

    @mock.patch.object(gh, "github_app_credentials_configured", return_value=True)
    def test_recently_checked_installation_is_throttled(self, _cfg):
        # liveness_checked_at within the probe interval -> skipped this tick.
        _make_install(self.founder, "888", checked_at=timezone.now())
        probe = mock.Mock(return_value=INSTALLATION_DEAD)
        with mock.patch.object(gh, "probe_installation_liveness", probe):
            summary = gh.run_github_installation_reconciliation_sweep()
        probe.assert_not_called()
        self.assertEqual(summary["checked"], 0)

    @mock.patch.object(gh, "github_app_credentials_configured", return_value=True)
    def test_batch_limit_bounds_probes_per_tick(self, _cfg):
        for i in range(4):
            _make_install(self.founder, f"batch-{i}")
        probe = mock.Mock(return_value=INSTALLATION_LIVE)
        with override_settings(GITHUB_INSTALLATION_RECONCILIATION_BATCH_LIMIT=2):
            with mock.patch.object(gh, "probe_installation_liveness", probe):
                summary = gh.run_github_installation_reconciliation_sweep()
        self.assertEqual(probe.call_count, 2)
        self.assertEqual(summary["checked"], 2)

    def test_sweep_skipped_when_app_unconfigured(self):
        _make_install(self.founder, "114549385")
        probe = mock.Mock(return_value=INSTALLATION_DEAD)
        with mock.patch.object(gh, "github_app_credentials_configured", return_value=False):
            with mock.patch.object(gh, "probe_installation_liveness", probe):
                summary = gh.run_github_installation_reconciliation_sweep()
        probe.assert_not_called()
        self.assertEqual(summary["status"], "skipped")
        self.assertEqual(summary["reason"], "github_app_unconfigured")
        # Nothing pruned, nothing stamped — we could not actually check.
        self.assertTrue(GitHubInstallation.objects.filter(installation_id="114549385").exists())

    @mock.patch.object(gh, "github_app_credentials_configured", return_value=True)
    def test_concurrent_reinstall_is_not_clobbered(self, _cfg):
        # If the row is written (auto_now updated_at bumped) between candidate
        # selection and the delete, the conditional delete must lose the race.
        _make_install(self.founder, LIVE_ID)  # ownership anchor
        _make_install(self.founder, "raced")

        def _probe(installation_id):
            if str(installation_id) == "raced":
                GitHubInstallation.objects.filter(installation_id="raced").update(
                    updated_at=timezone.now() + timedelta(seconds=5)
                )
                return INSTALLATION_DEAD
            return INSTALLATION_LIVE

        with mock.patch.object(gh, "probe_installation_liveness", _probe), \
                mock.patch.object(gh, "list_app_installation_ids", return_value={LIVE_ID}):
            summary = gh.run_github_installation_reconciliation_sweep()
        self.assertEqual(summary["pruned"], 0)
        self.assertEqual(summary["skipped_raced"], 1)
        self.assertTrue(GitHubInstallation.objects.filter(installation_id="raced").exists())

    @mock.patch.object(gh, "github_app_credentials_configured", return_value=True)
    def test_known_baseline_stale_rows_are_pruned_live_one_survives(self, _cfg):
        # A founder who installed the App three times: the two dead rows
        # disappear, the live one is untouched.
        _make_install(self.founder, "114549385")
        _make_install(self.founder, "140961835")
        _make_install(self.founder, LIVE_ID)
        liveness = _liveness_by_id({
            "114549385": INSTALLATION_DEAD,
            "140961835": INSTALLATION_DEAD,
            LIVE_ID: INSTALLATION_LIVE,
        })
        with mock.patch.object(gh, "probe_installation_liveness", liveness), \
                mock.patch.object(gh, "list_app_installation_ids", return_value={LIVE_ID}):
            summary = gh.run_github_installation_reconciliation_sweep()
        self.assertEqual(summary["pruned"], 2)
        self.assertEqual(summary["live"], 1)
        remaining = set(
            GitHubInstallation.objects.filter(user=self.founder).values_list(
                "installation_id", flat=True
            )
        )
        self.assertEqual(remaining, {LIVE_ID})

    @mock.patch.object(gh, "github_app_credentials_configured", return_value=True)
    def test_all_dead_pass_withheld_when_app_owns_no_local_rows(self, _cfg):
        # Every probe 404s and the configured App owns none of this DB's rows ->
        # credential/App-id mismatch, not real uninstalls -> refuse to delete.
        _make_install(self.founder, "114549385")
        _make_install(self.founder, "140961835")
        with mock.patch.object(gh, "probe_installation_liveness", return_value=INSTALLATION_DEAD), \
                mock.patch.object(gh, "list_app_installation_ids", return_value={"some-other-apps-install"}):
            summary = gh.run_github_installation_reconciliation_sweep()
        self.assertEqual(summary["status"], "aborted_ownership_unconfirmed")
        self.assertEqual(summary["dead_withheld"], 2)
        self.assertEqual(summary["pruned"], 0)
        self.assertEqual(GitHubInstallation.objects.filter(user=self.founder).count(), 2)

    @mock.patch.object(gh, "github_app_credentials_configured", return_value=True)
    def test_dead_rows_withheld_when_installation_list_unavailable(self, _cfg):
        # list_app_installation_ids returns None (transient/unreadable) -> cannot
        # confirm ownership -> do not delete.
        _make_install(self.founder, "114549385")
        with mock.patch.object(gh, "probe_installation_liveness", return_value=INSTALLATION_DEAD), \
                mock.patch.object(gh, "list_app_installation_ids", return_value=None):
            summary = gh.run_github_installation_reconciliation_sweep()
        self.assertEqual(summary["status"], "aborted_ownership_unconfirmed")
        self.assertEqual(summary["pruned"], 0)
        self.assertTrue(GitHubInstallation.objects.filter(installation_id="114549385").exists())

    @mock.patch.object(gh, "github_app_credentials_configured", return_value=True)
    def test_dead_row_still_listed_as_owned_is_withheld_but_unlisted_dead_is_pruned(self, _cfg):
        # Contradictory GitHub window: GET /app/installations still LISTS an id as
        # owned while POST .../access_tokens 404s for that SAME id. Deleting on the
        # 404 alone would hard-delete a still-live founder install (dropping its
        # refresh token; recovery needs a full OAuth re-auth). The row GitHub still
        # lists is withheld and logged; a dead row genuinely absent from the owned
        # list is still pruned in the same pass — proving the guard is selective.
        _make_install(self.founder, LIVE_ID)             # ownership anchor, live
        _make_install(self.founder, "contradicted")      # dead-probed, but still owned
        _make_install(self.founder, "genuinely-gone")    # dead-probed and not owned
        liveness = _liveness_by_id({
            LIVE_ID: INSTALLATION_LIVE,
            "contradicted": INSTALLATION_DEAD,
            "genuinely-gone": INSTALLATION_DEAD,
        })
        # GitHub's list still reports "contradicted" as owned; "genuinely-gone" is absent.
        owned = {LIVE_ID, "contradicted"}
        with mock.patch.object(gh, "probe_installation_liveness", liveness), \
                mock.patch.object(gh, "list_app_installation_ids", return_value=owned), \
                self.assertLogs("integrations.services.github_installations", level="WARNING") as logs:
            summary = gh.run_github_installation_reconciliation_sweep()

        # Still-owned dead row survives (not hard-deleted on the contradictory 404).
        self.assertTrue(GitHubInstallation.objects.filter(installation_id="contradicted").exists())
        # Dead row absent from the owned list is pruned as before.
        self.assertFalse(GitHubInstallation.objects.filter(installation_id="genuinely-gone").exists())
        self.assertTrue(GitHubInstallation.objects.filter(installation_id=LIVE_ID).exists())
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["pruned"], 1)
        self.assertEqual(summary["withheld_contradiction"], 1)
        self.assertEqual(summary["live"], 1)
        # The contradiction is surfaced for operators.
        self.assertTrue(
            any("contradicted" in line and "not pruning" in line for line in logs.output),
            logs.output,
        )
