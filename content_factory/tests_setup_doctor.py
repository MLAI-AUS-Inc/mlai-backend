"""The setup doctor reads real rows, names the cause, and writes nothing."""
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase, override_settings

from . import website_setup_doctor as doctor
from .founder_journey_testing import ALL_P1_FLAGS_ON
from .tests_live_url_verification import LISTING
from .tests_setup_merge_proof import SetupMergeFixture


@override_settings(**ALL_P1_FLAGS_ON)
class SetupDoctorReportTests(SetupMergeFixture, TestCase):
    def test_a_merged_setup_is_reported_by_what_the_live_page_shows(self):
        self.website.operations.filter(pk=self.op.pk).update(state="pending", attempts=4366)
        before = (self.website.operations.count(), self.website.targets.count())

        unseen = doctor.report()
        self.assertEqual(unseen["byCause"], {"merged_live_unknown": 1})

        seen = doctor.report(probe=doctor.live_marker_probe)
        row = seen["startups"][0]
        self.assertEqual((row["cause"], row["owner"], row["repair"]), ("merged_live_not_recorded", "us", "rederive_ready"))
        self.assertEqual(row["organizationId"], self.org.pk)
        self.assertEqual(self.fetch.call_args.args[0], f"https://{self.org.domain}/articles")

        self.fetch.return_value = (b"<html>old page</html>", {})
        self.assertEqual(doctor.report(probe=doctor.live_marker_probe)["byCause"], {"merged_not_live": 1})
        self.assertEqual((self.website.operations.count(), self.website.targets.count()), before)
        self.op.refresh_from_db()
        self.assertEqual((self.op.state, self.op.attempts), ("pending", 4366))

    def test_a_ready_site_is_left_out_and_the_command_prints_the_report(self):
        from io import StringIO
        import json
        out = StringIO()
        call_command("diagnose_stuck_setups", stdout=out)
        self.assertEqual(json.loads(out.getvalue())["notReady"], 1)
        from .website_models import WebsiteReadiness
        WebsiteReadiness.objects.update_or_create(connection=self.website, defaults={"state": "ready", "generation": self.website.generation})
        self.assertEqual(doctor.report()["notReady"], 0)
