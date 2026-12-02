"""Synthetic, database-free API and eligibility checks; no migration runner."""
import json
from types import SimpleNamespace
from unittest.mock import patch, MagicMock

from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIRequestFactory, force_authenticate
from .credits import configured_credits
from .views import KindnessCreditsView, _current_team, GenericHackathonResourceListView


def fixture():
    return {
        "title": "Sample builder credits", "intro": "Synthetic offer content.",
        "before_arrival": ["Use a test email."],
        "offers": [{"id": name, "title": name, "description": "Sample offer only.",
                    "steps": [{"text": "Sample setup step.", "links": [{"label": "Sample link", "url": "https://example.invalid/claim"}], "code": "SAMPLE-ONLY", "example": "print('fixture')"}],
                    "callouts": ["Terms unconfirmed."], "help": ["help@example.invalid"]}
                   for name in ["autohand", "exa", "prune"]],
        "footer": ["Sample prize wording."],
    }


class CreditsTests(SimpleTestCase):
    def call(self, team=None, user=None, slug="kindness"):
        request = APIRequestFactory().get(f"/api/v1/hackathons/{slug}/app/credits/")
        if user is not None:
            force_authenticate(request, user=user)
        with patch("generic_hackathons.views._get_hackathon", return_value=SimpleNamespace(slug=slug)), patch("generic_hackathons.views._current_team", return_value=team):
            return KindnessCreditsView.as_view()(request, slug=slug)

    def test_signed_out_is_denied_before_configuration_is_read(self):
        with patch("generic_hackathons.credits.configured_credits") as content:
            response = self.call()
        self.assertIn(response.status_code, (401, 403))
        content.assert_not_called()
        self.assertEqual(response["Cache-Control"], "private, no-store")

    def test_no_team_pending_luma_only_and_staff_without_team_are_denied(self):
        for state in ["no-team", "pending", "luma-only", "staff", "revoked", "other-event"]:
            with self.subTest(state=state), patch("generic_hackathons.credits.configured_credits") as content:
                user = SimpleNamespace(is_authenticated=True, is_staff=state == "staff", id=7)
                response = self.call(user=user)
                self.assertEqual(response.status_code, 403)
                content.assert_not_called()
                self.assertNotIn("offers", response.data)
                self.assertEqual(response["X-Robots-Tag"], "noindex, nofollow")

    def test_membership_query_is_scoped_to_actual_members_and_event(self):
        user, event = object(), object()
        with patch("generic_hackathons.views.GenericHackathonTeam.objects.filter") as query:
            _current_team(user, event)
        query.assert_called_once_with(hackathon=event, members=user)

    @override_settings(KINDNESS_CREDITS_JSON=json.dumps(fixture()))
    def test_creator_and_approved_member_receive_all_runtime_fields(self):
        for role in ["creator", "approved"]:
            response = self.call(team=SimpleNamespace(id=4), user=SimpleNamespace(is_authenticated=True, id=7, role=role))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data, fixture())
            self.assertEqual(response["Cache-Control"], "private, no-store")

    @override_settings(KINDNESS_CREDITS_JSON=json.dumps(fixture()))
    def test_membership_is_rechecked_after_revocation(self):
        user = SimpleNamespace(is_authenticated=True, id=7)
        self.assertEqual(self.call(team=object(), user=user).status_code, 200)
        self.assertEqual(self.call(user=user).status_code, 403)

    def test_other_event_never_receives_kindness_content(self):
        response = self.call(team=object(), user=SimpleNamespace(is_authenticated=True), slug="other")
        self.assertEqual(response.status_code, 404)

    def test_missing_malformed_incomplete_and_unsafe_config_fails_closed(self):
        unsafe = fixture()
        unsafe["offers"][0]["steps"][0]["links"][0]["url"] = "javascript:alert(1)"
        incomplete = fixture()
        incomplete["offers"].pop()
        duplicate = fixture()
        duplicate["offers"][1]["id"] = "autohand"
        for payload in ["", "{", "[]", "null", json.dumps(unsafe), json.dumps(incomplete), json.dumps(duplicate)]:
            with self.subTest(payload=payload), override_settings(KINDNESS_CREDITS_JSON=payload):
                self.assertIsNone(configured_credits())
                response = self.call(team=object(), user=SimpleNamespace(is_authenticated=True))
                self.assertEqual(response.status_code, 503)
                self.assertNotIn("offers", response.data)

    def test_resource_list_filters_before_serialization_for_participants(self):
        request = APIRequestFactory().get("/api/v1/hackathons/kindness/app/resources/")
        force_authenticate(request, user=SimpleNamespace(is_authenticated=True, is_staff=False))
        rows = MagicMock()
        filtered = rows.filter.return_value
        with patch("generic_hackathons.views._get_hackathon", return_value=object()), patch("generic_hackathons.views.GenericHackathonResource.objects.filter", return_value=rows), patch("generic_hackathons.views.GenericHackathonResourceSerializer") as serializer:
            serializer.return_value.data = []
            response = GenericHackathonResourceListView.as_view()(request, slug="kindness")
        self.assertEqual(response.status_code, 200)
        rows.filter.assert_called_once()
        serializer.assert_called_once_with(filtered, many=True)
