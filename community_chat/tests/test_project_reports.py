"""Synthetic role, signature, evidence, accounting and privacy regressions. No database."""
import hashlib
import json
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from coincurve import PrivateKey
from django.test import SimpleTestCase, override_settings
from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat import project_report_views as views
from core.models import User
from integrations.services.chat_projects.binding import ReviewRequired
from integrations.services.chat_projects.hours import project_hours
from integrations.services.chat_projects.relay import sign

URL = "/api/v1/community-chat/projects/report/"


def public(key):
    return key.public_key_xonly.format().hex()


def write(path, value):
    path.write_text(json.dumps(value))
    path.chmod(0o600)


@override_settings(STUDIO_REPORT_SOURCE_ENABLED=True, COMMUNITY_CHAT_RELAY_URL="wss://chat.mlai.au")
class ProjectReportTests(SimpleTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = Path(directory.name) / "clients.json"
        self.work = self.config.with_name("work.json")
        self.team, self.project, self.original, self.other = (str(uuid4()) for _ in range(4))
        self.user = User(pk=12, is_active=True, community_chat_profile_id=uuid4())
        self.relay, self.signer = PrivateKey(), PrivateKey()
        self.actor, self.lead, self.builder = public(self.signer), public(PrivateKey()), public(PrivateKey())
        self.mapping = {"team": self.team, "project": self.project, "readers": [str(self.user.community_chat_profile_id)]}
        self.source = {
            "work_manifest": str(self.work), "team": "TEAM", "linear_organization": "ORG",
            "project_ids": [self.original, self.other],
            "chat_projects": {
                "workspace": "TEAM", "organization": "ORG", "relay": public(self.relay),
                "projects": {self.original: self.mapping}, "contributors": {"one": "Designer"},
            },
        }
        self.invoice = {
            "id": "private-invoice", "number": "hidden-1", "supplier": "private supplier",
            "date": "2025-02-01", "evidence_ids": ["proof"], "hour_units": 6_000_001,
            "excluded_hour_units": 1_000_000, "unresolved_hour_units": 0, "allocation_note": "private exclusions",
        }
        self.row = {
            "id": "record", "project_id": self.original, "builder_id": "one", "description": "Design",
            "work_start": "2025-01-31", "work_end": "2025-02-01", "hour_units": 3_000_001,
            "date_basis": "work_dates", "allocation_note": "private note", "invoice_id": self.invoice["id"],
            "evidence_ids": ["proof"],
        }
        self.data = {
            "hours_reporting": True, "coverage": {"start": "2025-01-01", "through": "2025-03-01"},
            "as_of": "2025-03-03T20:00:00Z", "project_ids": self.source["project_ids"],
            "contractor_invoices": [self.invoice], "hours": [
                self.row,
                dict(self.row, id="other", description="Other project", project_id=self.other, hour_units=2_000_000),
                dict(self.row, id="submitted", invoice_id=None, submission_source="linear", hour_units=100_000),
                dict(self.row, id="recorded", invoice_id=None, hour_units=400_000),
            ],
        }
        self.manifest = {
            "snapshot": {
                "version": 1, "team": "TEAM", "organization": "ORG", "clients": {"owner": self.data},
                "evidence": {"proof": {"reference": "secret", "sha256": "a" * 64}},
            },
            "reviewed_at": "2025-03-03T20:00:00Z", "hours_complete_through": "2025-03-01T00:00:00Z",
        }
        self.access = {"lead": self.lead, "clients": [self.actor], "builders": [self.builder]}
        self.version = 1
        self.archived = None
        self.role = "guest"
        self.private = True
        self.installation = True
        self.admin = "member"

    def state(self):
        return [
            sign(self.relay, 39000, [["d", self.team], ["private" if self.private else "public"], ["t", "tracker"]]),
            sign(self.relay, 39002, [["d", self.team], ["p", self.actor, "", self.role]]),
            sign(self.relay, 39101, [["d", self.project], ["h", self.team], ["v", str(self.version)]], json.dumps({
                "version": self.version, "id": self.project, "lead": self.lead,
                "access": self.access, "archived_at": self.archived,
            })),
        ]

    def post(self, *, events=None, **fields):
        write(self.config, {"owner": self.source})
        write(self.work, self.manifest)
        body = views.query_bytes(self.team, self.project, public(self.relay))
        proof = sign(self.signer, 27235, [
            ["u", views.QUERY_URL], ["method", "POST"], ["payload", hashlib.sha256(body).hexdigest()],
            ["nonce", str(uuid4())],
        ])
        request = APIRequestFactory().post(URL, {
            "team": self.team, "project": self.project, "version": 1,
            "type": "breakdown", "proof": proof, **fields,
        }, format="json")
        force_authenticate(request, user=self.user)
        request.community_chat_public_key = self.actor
        request.community_chat_installation_id = "device"
        with (override_settings(STUDIO_REPORT_SOURCE_CONFIG=str(self.config)),
              patch.object(views, "has_verified_installation", return_value=self.installation),
              patch.object(views, "mlai_admin_role", return_value=self.admin),
              patch.object(views, "_fetch", return_value=self.state() if events is None else events)):
            response = resolve(URL).func(request)
        self.assertIn("no-store", response["Cache-Control"])
        return response

    def test_availability_is_a_current_scope_check_without_accessing_work(self):
        # Shared test vector with the browser and native signing client.
        self.assertEqual(hashlib.sha256(views.query_bytes("team", "project", "relay")).hexdigest(),
                         "348ac377dfc7ee198d7b4cc054b4a2fee887f3d222320296c3f025a62566a541")
        with patch.object(views, "load_work", side_effect=AssertionError):
            response = self.post(type="availability")
            self.assertEqual(response.data, {
                "team": self.team, "project": self.project, "version": 1, "available": True,
            })
            self.assertEqual(self.post(type="availability", start="2025-01-01", end="2025-01-02").status_code, 400)
            self.mapping["readers"] = []
            self.assertEqual(self.post(type="availability").status_code, 403)
            self.assertEqual(self.post().status_code, 403)

    def test_project_only_approved_hours_preserve_every_microhour_and_hide_private_fields(self):
        response = self.post()
        self.assertEqual(response.status_code, 200)
        result = response.data
        self.assertEqual(result["totals"], {"reviewed": 3_400_001, "submitted": 100_000, "matched": 3_000_001})
        self.assertEqual(result["gaps"], ["coverage", "submissions"])
        self.assertEqual(result["periods"], [
            {"label": "2025-01", "reviewed": 1_700_001, "submitted": 50_000},
            {"label": "2025-02", "reviewed": 1_700_000, "submitted": 50_000},
        ])
        self.assertEqual(len(result["entries"]), 3)
        self.assertEqual(result["contributors"][0]["label"], "Designer")
        self.assertTrue(result["estimated"])
        text = json.dumps(result)
        for hidden in ("private", "secret", "hidden-1", "Other project", self.other, self.original, self.lead):
            self.assertNotIn(hidden, text)
        summary = self.post(type="hours", start="2025-02-01", end="2025-02-14").data
        self.assertEqual(summary["entries"], [])
        self.assertEqual(summary["totals"]["matched"], 1_500_000)
        self.assertEqual(summary["periods"][0]["label"], "2025-02-01")

    def test_missing_coverage_is_never_zero_and_only_certified_empty_period_is_zero(self):
        self.assertEqual(self.post(start="2025-01-01", end="2025-01-14").data["totals"]["reviewed"], 0)
        for start, end in [("2025-04-01", "2025-04-30"), ("2025-03-01", "2025-03-01")]:
            result = self.post(start=start, end=end).data
            self.assertEqual(result["status"], "unavailable")
            self.assertNotIn("totals", result)
        self.assertEqual(self.post(start="2025-01-01").status_code, 400)
        self.assertEqual(self.post(start="2025-02-01", end="2025-01-01").status_code, 400)

    def test_invalid_or_unbalanced_work_source_is_withheld(self):
        for target, field, value in [
            (self.invoice, "hour_units", 4), (self.row, "evidence_ids", ["missing"]),
            (self.row, "hour_units", True), (self.row, "project_id", "unknown"),
            (self.data, "hours_reporting", False), (self.data, "hours", [self.row, self.row]),
            (self.manifest["snapshot"], "organization", "other"),
        ]:
            with self.subTest(field=field), patch.dict(target, {field: value}):
                self.assertEqual(self.post().status_code, 503)

    def test_stale_or_forged_signed_access_and_private_team_revocation_fail_closed(self):
        events = self.state()
        events[2]["content"] = "{}"
        for rows in (events, self.state()[:-1], self.state() + [self.state()[0]]):
            self.assertEqual(self.post(events=rows).status_code, 403)
        for key, value in [("role", "removed"), ("private", False), ("archived", 1),
                           ("installation", False), ("version", 2), ("actor", self.builder)]:
            with self.subTest(key=key), patch.object(self, key, value):
                self.assertEqual(self.post().status_code, 403)
        with patch.dict(self.mapping, {"readers": []}):
            self.assertEqual(self.post().status_code, 403)
        with patch.dict(self.source["chat_projects"]["projects"], {self.other: self.mapping}):
            self.assertEqual(self.post().status_code, 403)

    def test_current_lead_or_full_admin_plus_team_admin_only(self):
        self.role = "member"
        self.lead = self.actor
        self.access.update(lead=self.actor, clients=[public(PrivateKey())])
        self.assertEqual(self.post().status_code, 200)
        self.access = None
        self.admin = "admin"
        self.assertEqual(self.post().status_code, 403)
        self.role = "owner"
        self.assertEqual(self.post().status_code, 200)
        self.admin = "committee"
        self.assertEqual(self.post().status_code, 403)

    def test_client_can_also_build_or_lead_without_bypassing_reader_approval(self):
        self.role = "member"
        self.access["builders"] = [self.actor]
        self.assertEqual(self.post().status_code, 200)
        self.lead = self.actor
        self.access["lead"] = self.actor
        self.assertEqual(self.post().status_code, 403)
        self.access["builders"] = []
        self.assertEqual(self.post().status_code, 200)
        with patch.dict(self.mapping, {"readers": []}):
            self.assertEqual(self.post().status_code, 403)
        self.access["clients"].append(self.actor)
        self.assertEqual(self.post().status_code, 403)

    def test_only_signed_current_person_aliases_grant_report_access(self):
        historical = public(PrivateKey())
        self.access["clients"] = [historical]
        self.assertEqual(self.post().status_code, 403)
        events = self.state()
        person = str(uuid4())
        tags = [*events[1]["tags"], ["tracker-person", self.actor, person],
                ["tracker-person", historical, person]]
        events[1] = sign(self.relay, 39002, tags)
        self.assertEqual(self.post(events=events).status_code, 200)
        events[1] = sign(self.relay, 39002, [*tags, ["tracker-person", historical, str(uuid4())]])
        self.assertEqual(self.post(events=events).status_code, 403)
        events[1] = sign(self.relay, 39002, [tags[0], *tags[2:]])
        self.assertEqual(self.post(events=events).status_code, 403)

    def test_builders_and_unverified_device_proofs_do_not_read_work(self):
        self.role = "member"
        self.access.update(clients=[public(PrivateKey())], builders=[self.actor])
        with patch.object(views, "load_work", side_effect=AssertionError):
            self.assertEqual(self.post().status_code, 403)
            self.assertEqual(self.post(proof={}).status_code, 403)
        with self.assertRaises(ReviewRequired):
            project_hours(self.manifest, self.source, "owner", self.other,
                          start=date(2026, 1, 1), end=date(2025, 1, 1))
