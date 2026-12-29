"""Offline exercise of the synthetic Pulse and article data behind the Muse review endpoint."""
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from django.utils.timezone import now
from rest_framework.exceptions import PermissionDenied, Throttled, ValidationError

from startup_updates.mcp import articles, muse_fixtures as fixtures, private_drafts, tools


@override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                                       "LOCATION": "muse-fixtures-only"}})
class MuseFixtureTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        for target in (articles, tools):
            self.enterContext(patch.object(target, "call_tool", side_effect=AssertionError("Live adapter reached")))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("Network access")))
        self.actor = "test-tenant:test-user:" + uuid4().hex
        self.company = self.startup(self.actor)
        self.month = (now().astimezone(fixtures._ZONE).date().replace(day=1) - timedelta(days=1)).isoformat()[:7]

    def startup(self, actor):
        result = fixtures.call(actor, "list_startups", {})
        self.assertTrue(result["simulation"])
        self.assertFalse(result["willPublish"])
        self.assertIn("test only", result["startups"][0]["name"])
        return result["startups"][0]["id"]

    def call(self, name, **args):
        result = fixtures.call(self.actor, name, {"companyId": self.company, **args})
        self.assertEqual(result["companyId"], self.company)
        self.assertTrue(result["simulation"])
        self.assertFalse(result["willPublish"])
        self.assertNotIn("reviewUrl", result)
        return result

    def article(self):
        card, = self.call("list_articles", limit=1)["drafts"]
        return self.call("get_article_draft", runId=card["runId"])

    def test_uses_shared_contract_and_never_routes_to_publishing(self):
        self.assertEqual(set(fixtures._SCHEMAS), private_drafts.TOOLS)
        self.assertEqual(self.startup(self.actor), self.company)
        self.assertEqual([], self.call("get_startup_account")["connections"])
        for name in ("publish_article", "get_social_calendar", "generate_article", "schedule_social_post", []):
            with self.assertRaises(ValidationError):
                fixtures.call(self.actor, name, {})
        for grant in ("", "  ", None):
            with self.assertRaises(PermissionDenied):
                fixtures.call(grant, "list_startups", {})
        for bad in ({"limit": 51}, {"limit": True}, {"other": "extra"}):
            with self.assertRaises(ValidationError):
                self.call("list_articles", **bad)

    def test_different_user_tenant_or_login_cannot_read_or_change_other_drafts(self):
        run = self.article()["runId"]
        row = self.call("get_monthly_update_brief", month=self.month)["existingDrafts"][0]
        for actor in (self.actor.replace("test-user", "another-user"),
                      self.actor.replace("test-tenant", "another-tenant"), self.actor + ":fresh-login"):
            other = self.startup(actor)
            self.assertNotEqual(other, self.company)
            for name, args in (
                ("get_startup_account", {"companyId": self.company}),
                ("get_article_draft", {"companyId": other, "runId": run}),
                ("get_draft_status", {"companyId": other, "updateId": row["updateId"]}),
                ("save_narrative_draft", {"companyId": other, "updateId": row["updateId"],
                                          "expectedRevision": row["revisionId"], "requestId": str(uuid4()),
                                          "month": self.month, "narrative": {"summary": "Other update"}}),
            ):
                with self.assertRaises(PermissionDenied):
                    fixtures.call(actor, name, args)

    def test_pulse_create_read_revise_retry_and_stale_revision(self):
        brief = self.call("get_monthly_update_brief", month=self.month)
        self.assertEqual(len(brief["existingDrafts"]), 1)
        self.assertEqual(brief["reportingPeriod"]["timezone"], "Australia/Melbourne")
        args = dict(month=self.month, requestId=str(uuid4()), narrative={"summary": "Fictional product demo"})
        first = self.call("save_narrative_draft", **args)
        self.assertFalse(first["replayed"])
        self.assertTrue(self.call("save_narrative_draft", **args)["replayed"])
        self.assertEqual(len(self.call("get_monthly_update_brief", month=self.month)["existingDrafts"]), 2)
        with self.assertRaises(ValidationError):
            self.call("save_narrative_draft", **dict(args, narrative={"summary": "Different"}))
        args.update(updateId=first["updateId"], expectedRevision=first["revisionId"], requestId=str(uuid4()),
                    narrative={"summary": "Edited fictional demo"})
        revision = self.call("save_narrative_draft", **args)
        self.assertNotEqual(revision["revisionId"], first["revisionId"])
        self.assertNotEqual(revision["revisionHash"], first["revisionHash"])
        with self.assertRaises(ValidationError):
            self.call("save_narrative_draft", **dict(args, requestId=str(uuid4())))
        status = self.call("get_draft_status", updateId=first["updateId"])
        self.assertEqual(status["revisionId"], revision["revisionId"])
        self.assertTrue(status["requiresReview"])

    def test_real_pulse_validators_reject_unsafe_and_out_of_scope_data(self):
        base = dict(month=self.month, requestId=str(uuid4()), narrative={"summary": "Fictional demo"})
        for bad in ({"month": "2000-13"}, {"month": "2100-01"}, {"requestId": "invalid"},
                    {"narrative": {"summary": "test", "finance": 42}}, {"expectedRevision": 4},
                    {"sources": [{"title": "Example", "provider": "example", "occurredAt": "2025-02-31T00:00:00Z"}]},
                    {"sources": [{"title": "Example", "provider": "example", "url": "file:///test"}]}):
            with self.assertRaises(ValidationError):
                self.call("save_narrative_draft", **{**base, **bad})
        with self.assertRaises(ValidationError):
            self.call("get_monthly_update_brief", month=self.month,
                      activityWindow={"startInclusive": "2025-02-01", "endExclusive": "2025-02-02"})

    def test_article_revision_is_atomic_private_and_replay_safe(self):
        article = self.article()
        field = article["fields"][0]
        edit = {"fieldId": field["id"], "originalValue": field["value"], "value": "Fictional new opening."}
        args = dict(runId=article["runId"], expectedRevision=article["revision"], idempotencyKey=str(uuid4()),
                    textEdits=[edit])
        for bad in ([{**edit, "value": "![media](https://example.invalid/private.png)"}],
                    [edit, edit], [edit, {**edit, "fieldId": "body", "originalValue": "incorrect"}]):
            with self.assertRaises(ValidationError):
                self.call("revise_article_draft", **dict(args, textEdits=bad))
        self.assertEqual(article, self.article())
        saved = self.call("revise_article_draft", **args)
        self.assertTrue(self.call("revise_article_draft", **args)["replayed"])
        self.assertNotEqual(saved["revision"], article["revision"])
        for update in ({"textEdits": [{**edit, "value": "Different text"}]}, {"idempotencyKey": str(uuid4())}):
            with self.assertRaises(ValidationError):
                self.call("revise_article_draft", **{**args, **update})
        latest = self.article()
        self.assertEqual(latest["fields"][0]["value"], edit["value"])
        self.assertIn(edit["value"], latest["articleExport"]["markdown"])
        self.assertEqual(saved["revision"], latest["revision"])

    def test_locked_writes_fail_closed_and_state_is_ephemeral(self):
        key, *_ = fixtures._identity(self.actor)
        self.assertNotIn(self.actor, key)
        self.assertLessEqual(fixtures._TTL, 24 * 60 * 60)
        previous = self.article()
        cache.set(key + ":lock", "another writer", 30)
        with self.assertRaises(Throttled):
            self.call("save_narrative_draft", month=self.month, requestId=str(uuid4()), narrative={"summary": "Demo"})
        self.assertEqual(cache.get(key + ":lock"), "another writer")
        cache.delete(key)
        self.assertNotEqual(self.article()["revision"], previous["revision"])
