"""The setup doctor names one cause from facts, never from the step the chain is on."""
from django.test import SimpleTestCase

from content_factory import website_setup_doctor as doctor


def cause(**facts):
    return doctor.diagnose(facts)["cause"]


class SetupDoctorTests(SimpleTestCase):
    def test_every_cause_has_an_owner_and_only_our_causes_name_a_repair(self):
        for name, (owner, repair, description) in doctor.CAUSES.items():
            self.assertIn(owner, {"us", "founder", "staff"}, name)
            self.assertTrue(description, name)
            if repair:
                self.assertEqual(owner, "us", name)

    def test_mlai_merged_and_live_but_still_waiting_is_ours_to_finish(self):
        # 11 Dec 2026: 4,366 attempts on "waiting_for_deployment" after the page was live.
        verdict = doctor.diagnose({"connection_state": "connected", "operation_state": "pending", "operation_status": "waiting_for_deployment",
                                   "attempts": 4366, "run_status": "completed", "merged": True, "marker_live": True, "idle_seconds": 10**6})
        self.assertEqual((verdict["cause"], verdict["owner"], verdict["repair"], verdict["stale"]),
                         ("merged_live_not_recorded", "us", "rederive_ready", True))

    def test_merged_setups_split_on_what_the_live_page_shows(self):
        self.assertEqual(cause(operation_state="pending", merged=True, marker_live=False), "merged_not_live")
        self.assertEqual(cause(operation_state="pending", merged=True, marker_live=None), "merged_live_unknown")

    def test_lost_access_and_staff_ownership_come_first(self):
        self.assertEqual(cause(connection_state="revoked", merged=True, marker_live=True), "github_access_lost")
        self.assertEqual(cause(connection_state="connected", staff_fixing=True, operation_state="needs_attention"), "with_staff")
        self.assertEqual(cause(connection_state="connected"), "not_started")

    def test_an_approval_without_a_pull_request_is_ours_and_with_one_is_githubs(self):
        # 10 Dec 2026: a slow approve answer lost the approval and no merge could follow.
        self.assertEqual(cause(run_status="awaiting_approval", approved=True, has_pull_request=False), "approved_no_pull_request")
        self.assertEqual(cause(run_status="awaiting_approval", approved=True, has_pull_request=True), "publish_waiting_on_github")

    def test_a_preview_built_on_older_code_is_rebuilt_not_shown_as_an_error(self):
        # 7 Dec 2026: "Saved preview no longer matches" with a disabled button and no rebuild.
        self.assertEqual(cause(run_status="awaiting_approval", preview_source_sha="a" * 40, observed_sha="b" * 40), "preview_out_of_date")
        self.assertEqual(cause(run_status="awaiting_approval", preview_source_sha="a" * 40, observed_sha="a" * 40), "waiting_for_founder_review")

    def test_stops_go_to_whoever_can_move_them(self):
        self.assertEqual(cause(operation_state="needs_attention", user_action="reconnect_github"), "founder_action")
        self.assertEqual(cause(operation_state="needs_attention", failure_class="strategy"), "setup_approach_failed")
        self.assertEqual(cause(operation_state="failed", failure_class="unsupported"), "unsupported")
        self.assertEqual(cause(operation_state="failed", failure_class=""), "unknown")

    def test_open_the_run_and_retry_do_not_make_a_stop_the_founders(self):
        # Production, 11 Dec 2026: Studio Narrm, Preforma, Examon, Rally Health and Dolra.
        for code, failure_class, action in (("ARTICLE_DIRECTORY_AGENT_BUDGET", "strategy", "open_run"), ("UNCLASSIFIED", "repairable", "open_run"),
                                            ("article_surface_unresolved", "repairable", "retry"), ("sandbox_authority_changed", "repairable", "open_run")):
            verdict = doctor.diagnose({"operation_state": "needs_attention", "run_status": "failed", "failure_class": failure_class,
                                       "stop_code": code, "user_action": action})
            self.assertEqual((verdict["cause"], verdict["owner"]), ("setup_approach_failed", "us"), code)
        self.assertEqual(cause(operation_state="stopped", failure_class="unsupported", user_action="choose_article_channel"), "founder_action")

    def test_a_final_stop_on_a_passing_fault_is_restarted(self):
        # Production, 11 Dec 2026: worker_unavailable left one startup stopped for 19 days.
        self.assertEqual(cause(operation_state="needs_attention", run_status="blocked", failure_class="transient"), "stopped_on_passing_fault")

    def test_a_step_that_keeps_repeating_is_not_called_working(self):
        self.assertEqual(cause(operation_state="pending", attempts=3), "working")
        self.assertEqual(cause(operation_state="pending", attempts=10), "repeating_without_progress")
        self.assertEqual(cause(operation_state="pending", attempts=40, failure_class="transient"), "repeating_without_progress")

    def test_only_our_causes_can_be_stale(self):
        self.assertFalse(doctor.diagnose({"run_status": "awaiting_approval", "idle_seconds": 10**6})["stale"])
        self.assertTrue(doctor.diagnose({"operation_state": "pending", "attempts": 12, "idle_seconds": 1801})["stale"])
