"""Linear/Plane people resolve to MLAI accounts, including by verified alias."""

from io import StringIO
from unittest.mock import Mock, patch

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from community_chat.models import CommunityChatDevice, DeviceBindingStatus
from community_chat.tracker_people import resolve_tracker_people
from core.models import User, UserEmailAlias

KEY = "a" * 64


class TrackerPeopleTests(TestCase):
    def setUp(self):
        self.alan = User.objects.create_user(email="alan@example.com")
        UserEmailAlias.objects.create(user=self.alan, email="alan.linear@example.com", verified_at=timezone.now())
        self.sam = User.objects.create_user(email="sam@example.com")
        CommunityChatDevice.objects.create(user=self.sam, public_key=KEY, status=DeviceBindingStatus.VERIFIED)

    def test_primary_email_with_device_key_is_ready(self):
        [sam] = resolve_tracker_people(["Sam@Example.com"])
        self.assertEqual((sam.user_id, sam.via_alias, sam.device_keys), (self.sam.pk, False, [KEY]))
        self.assertEqual(sam.profile_id, str(self.sam.community_chat_profile_id))

    def test_verified_alias_resolves_to_the_account(self):
        [alan] = resolve_tracker_people(["alan.linear@example.com"])
        self.assertEqual((alan.user_id, alan.via_alias, alan.device_keys), (self.alan.pk, True, []))

    def test_unverified_alias_inactive_user_and_revoked_key_do_not_count(self):
        UserEmailAlias.objects.create(user=self.sam, email="sam.unverified@example.com")
        gone = User.objects.create_user(email="gone@example.com")
        User.objects.filter(pk=gone.pk).update(is_active=False)
        CommunityChatDevice.objects.filter(public_key=KEY).update(revoked_at=timezone.now())

        unverified, inactive, sam, unknown = resolve_tracker_people(
            ["sam.unverified@example.com", gone.email, "sam@example.com", "nobody@example.com"]
        )

        self.assertFalse(unverified.matched)
        self.assertFalse(inactive.matched)
        self.assertEqual(sam.device_keys, [])
        self.assertFalse(unknown.matched)

    def test_command_reports_each_person(self):
        out = StringIO()
        call_command(
            "check_tracker_people",
            email=["sam@example.com", "alan.linear@example.com", "nobody@example.com"],
            stdout=out,
        )
        lines = out.getvalue().splitlines()
        self.assertTrue(lines[0].startswith("ready"))
        self.assertTrue(lines[1].startswith("needs sign-in"))
        self.assertIn("(via alias)", lines[1])
        self.assertTrue(lines[2].startswith("unmatched"))
        self.assertIn("1 ready, 1 need to sign in to MLAI Chat, 1 unmatched.", out.getvalue())

    @override_settings(LINEAR_API_KEY="lin_test")
    def test_command_reads_active_human_linear_users(self):
        page = {"data": {"users": {
            "nodes": [
                {"id": "L1", "email": "alan.linear@example.com", "active": True},
                {"id": "L2", "email": "bot@linear.app", "active": True},
                {"id": "L3", "email": "left@example.com", "active": False},
            ],
            "pageInfo": {"hasNextPage": False, "endCursor": None},
        }}}
        response = Mock(status_code=200, content=b"{}", json=Mock(return_value=page))
        out = StringIO()
        with patch("community_chat.management.commands.check_tracker_people.requests.post", return_value=response):
            call_command("check_tracker_people", from_linear=True, stdout=out)

        self.assertIn("linear:L1", out.getvalue())
        self.assertNotIn("linear.app", out.getvalue())
        self.assertNotIn("left@example.com", out.getvalue())
        self.assertIn("(via alias)", out.getvalue())
