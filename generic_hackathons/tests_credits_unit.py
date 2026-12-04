"""Synthetic, database-free API and eligibility checks; no migration runner."""
import json
from io import StringIO
from tempfile import TemporaryDirectory
from pathlib import Path
from django.core.management import call_command
from django.core.management.base import CommandError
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

    def test_mocked_absent_membership_denies_participant_and_staff(self):
        for state in ["participant", "staff"]:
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
    def test_mocked_existing_membership_receives_all_runtime_fields(self):
        response = self.call(team=SimpleNamespace(id=4), user=SimpleNamespace(is_authenticated=True, id=7))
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


class CreditsValidatorTests(SimpleTestCase):
    def check(self, raw, valid=False, **kwargs):
        out, err = StringIO(), StringIO()
        with override_settings(KINDNESS_CREDITS_JSON=raw):
            if valid:
                call_command("check_kindness_credits", stdout=out, stderr=err, **kwargs)
            else:
                with self.assertRaises(CommandError) as raised:
                    call_command("check_kindness_credits", stdout=out, stderr=err, **kwargs)
                err.write(str(raised.exception))
                self.assertIsNone(configured_credits())
        return out.getvalue() + err.getvalue()

    def test_nested_diagnostics_never_echo_values_or_raw_errors(self):
        payload = fixture()
        payload.pop("title")
        payload["offers"][1]["id"] = "PRIVATE-COUPON-DO-NOT-PRINT"
        payload["offers"][1]["steps"][0]["links"][0]["url"] = "http://secret-user:secret-password@example.invalid/private-claim"
        payload["offers"][1]["steps"][0]["code"] = "PRIVATE-CODE" * 100
        payload["SECRET-UNKNOWN-FIELD"] = "PRIVATE-UNKNOWN-VALUE"
        output = self.check(json.dumps(payload))
        for field in ["content.title", "content.offers[1].id", "content.offers[1].steps[0].links[0].url", "content.offers[1].steps[0].code"]:
            self.assertIn(field, output)
        for value in ["PRIVATE", "secret-user", "secret-password", "private-claim", "SECRET-UNKNOWN", "example.invalid", "not a valid choice", "http://"]:
            self.assertNotIn(value, output)

    def test_missing_malformed_oversized_and_non_object_are_safe(self):
        for raw in ["", '{"PRIVATE-RAW-ERROR":', '"PRIVATE-STRING"', "null", "[]", "PRIVATE-OVERSIZED" * 10_000, "[" * 2000]:
            with self.subTest(kind=type(raw).__name__):
                output = self.check(raw)
                self.assertIn("content", output)
                self.assertNotIn("PRIVATE", output)

    def test_order_duplicates_and_subsets_stay_fail_closed(self):
        for ids in [["autohand", "exa"], ["autohand", "exa", "exa"], ["prune", "exa", "autohand"]]:
            payload = fixture()
            payload["offers"] = [{**payload["offers"][0], "id": partner} for partner in ids]
            self.assertIn("exactly three offers in order", self.check(json.dumps(payload)))

    def test_valid_config_reports_success_without_content(self):
        output = self.check(json.dumps(fixture()), valid=True)
        self.assertIn("is valid", output)
        self.assertNotIn("SAMPLE", output)
        self.assertNotIn("example.invalid", output)

    def test_private_candidate_file_and_read_error_are_redacted(self):
        with TemporaryDirectory() as directory:
            candidate = Path(directory) / "PRIVATE-FILENAME.json"
            candidate.write_text(json.dumps(fixture()), encoding="utf-8")
            self.assertIn("is valid", self.check("", valid=True, file=str(candidate)))
            candidate.write_bytes(b"\xffPRIVATE-INVALID-ENCODING")
            self.assertNotIn("PRIVATE", self.check("", file=str(candidate)))
            candidate.unlink()
            self.assertNotIn("PRIVATE", self.check("", file=str(candidate)))


class DeadlineIntegrationUnitTests(SimpleTestCase):
    """Main's URL and pre-write deadline guard, with a synthetic event, no DB."""
    def test_detail_and_credits_urls_coexist(self):
        from django.urls import resolve
        from .views import GenericHackathonDetailView
        self.assertIs(resolve("/api/v1/hackathons/kindness/app/").func.view_class, GenericHackathonDetailView)
        self.assertIs(resolve("/api/v1/hackathons/kindness/app/credits/").func.view_class, KindnessCreditsView)

    def test_detail_reports_current_deadline_and_closed_state(self):
        from .views import GenericHackathonDetailView
        for closed in [False, True]:
            event = SimpleNamespace(name="Fixture", slug="kindness", start_date=None, end_date=None,
                                    submission_deadline="2026-12-05T04:00:00Z", submissions_closed=lambda: closed)
            request = APIRequestFactory().get("/api/v1/hackathons/kindness/app/")
            force_authenticate(request, user=SimpleNamespace(is_authenticated=True))
            with patch("generic_hackathons.views._get_hackathon", return_value=event):
                response = GenericHackathonDetailView.as_view()(request, slug="kindness")
            self.assertEqual(response.data["submission_deadline"], event.submission_deadline)
            self.assertEqual(response.data["submissions_closed"], closed)

    def test_closed_submission_is_denied_before_membership_or_write(self):
        from .views import GenericHackathonSubmissionListCreateView
        event = SimpleNamespace(submission_deadline="2020-01-01T00:00:00Z", submissions_closed=lambda: True)
        request = APIRequestFactory().post("/api/v1/hackathons/kindness/app/submissions/", {"title": "Fixture"})
        force_authenticate(request, user=SimpleNamespace(is_authenticated=True, is_staff=False))
        with patch("generic_hackathons.views._get_hackathon", return_value=event), patch("generic_hackathons.views._current_team") as team:
            response = GenericHackathonSubmissionListCreateView.as_view()(request, slug="kindness")
        self.assertEqual(response.status_code, 403)
        team.assert_not_called()
        self.assertEqual(response.data["submission_deadline"], event.submission_deadline)


class CreditsBase64ConfigTests(SimpleTestCase):
    """Deploys carry the content as URL-safe base64, since raw JSON isn't safe in a Compose .env."""

    def test_base64_setting_is_used_when_raw_is_empty(self):
        import base64

        encoded = base64.urlsafe_b64encode(json.dumps(fixture()).encode("utf-8")).decode("ascii").rstrip("=")
        with override_settings(KINDNESS_CREDITS_JSON="", KINDNESS_CREDITS_ENCODED=encoded):
            content = configured_credits()
        self.assertIsNotNone(content)
        self.assertEqual([offer["id"] for offer in content["offers"]], ["autohand", "exa", "prune"])

    def test_raw_setting_wins_over_base64(self):
        import base64

        other = fixture()
        other["title"] = "From base64"
        encoded = base64.urlsafe_b64encode(json.dumps(other).encode("utf-8")).decode("ascii")
        with override_settings(KINDNESS_CREDITS_JSON=json.dumps(fixture()), KINDNESS_CREDITS_ENCODED=encoded):
            self.assertNotEqual(configured_credits()["title"], "From base64")

    def test_bad_base64_fails_closed(self):
        for encoded in ("not base64!!", "////", "e30="):  # e30= is "{}": valid base64, invalid content
            with self.subTest(encoded=encoded), override_settings(KINDNESS_CREDITS_JSON="", KINDNESS_CREDITS_ENCODED=encoded):
                self.assertIsNone(configured_credits())
