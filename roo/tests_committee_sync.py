"""``sync_committee_points_admins`` is retired (02 §9.4): it refuses and changes nothing."""

import inspect
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.test import TestCase

from .management.commands import sync_committee_points_admins
from .models import PointsAdmin


User = get_user_model()


class SyncCommitteePointsAdminsRetiredTests(TestCase):
    def run_command(self, *args):
        with self.assertRaises(CommandError) as caught:
            call_command("sync_committee_points_admins", *args, stdout=StringIO())
        return str(caught.exception)

    def test_dry_run_and_apply_refuse_and_write_nothing(self):
        admin = User.objects.create_user(email="admin@example.test", slack_id="UADMIN")
        PointsAdmin.objects.create(slack_user_id="UADMIN", user=admin, role="admin", portfolio="tech")
        other = User.objects.create_user(email="other@example.test", slack_id="UOTHER")
        PointsAdmin.objects.create(slack_user_id="UOTHER", user=other, role="committee")
        before = list(PointsAdmin.objects.order_by("pk").values("role", "is_active", "portfolio"))

        for args in ((), ("--apply",)):
            with self.subTest(args=args):
                self.assertIn("Users and teams", self.run_command(*args))

        self.assertEqual(list(PointsAdmin.objects.order_by("pk").values("role", "is_active", "portfolio")), before)

    def test_the_roster_and_its_personal_details_are_gone(self):
        source = inspect.getsource(sync_committee_points_admins)
        self.assertNotIn("@", source)
        self.assertFalse(hasattr(sync_committee_points_admins, "COMMITTEE"))
