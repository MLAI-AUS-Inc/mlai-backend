"""Badge-report recipient access tests that do not construct a database."""

from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from community_chat.volunteer.badges import recipients


class ReportRosterTests(SimpleTestCase):
    @override_settings(BADGE_DIGEST_RECIPIENT_ACCOUNT_IDS="2,3,4,5,3")
    def test_exact_roster_honours_mutes_and_limits_access(self):
        coverage = {
            2: recipients.Coverage(2, owner=True, role="admin", slack_id="U2"),
            3: recipients.Coverage(3, role="committee", slack_id="U3"),
            4: recipients.Coverage(4, role=None, slack_id="U4"),
            5: recipients.Coverage(5, muted=True, role="admin", slack_id="U5"),
        }
        with patch.object(recipients, "coverage_for", return_value=coverage) as load:
            roster = recipients.digest_recipients()
        load.assert_called_once_with({2, 3, 4, 5})
        self.assertEqual([(row.user_id, row.source, row.is_owner) for row in roster], [
            (2, "owner", True), (3, "requested", False), (4, "report_only", False),
        ])

    @override_settings(BADGE_DIGEST_RECIPIENT_ACCOUNT_IDS="")
    def test_default_roster_never_promotes_a_non_admin(self):
        coverage = {2: recipients.Coverage(2, opt_in=True, slack_id="U2")}
        with patch.object(recipients, "candidate_ids", return_value={2}), patch.object(
            recipients, "coverage_for", return_value=coverage
        ):
            self.assertEqual(recipients.digest_recipients(), [])
