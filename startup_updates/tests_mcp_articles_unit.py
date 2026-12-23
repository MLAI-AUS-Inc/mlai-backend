"""Database-free authorization and input contracts for opt-in Articles tools."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.test import SimpleTestCase
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError

from startup_updates.mcp import articles


class ArticleMCPBoundaryTests(SimpleTestCase):
    def setUp(self):
        self.company_id = str(uuid4())
        self.principal = SimpleNamespace(user=SimpleNamespace(pk=1), grant={"id": "grant-1", "company_id": self.company_id})
        self.company = SimpleNamespace(pk=self.company_id)
        self.generate = {"companyId": self.company_id, "topic": "Australian AI research", "expectedCostPoints": 6,
            "idempotencyKey": str(uuid4()), "websiteConnection": {"website_connection_id": str(uuid4()), "connection_generation": 2, "connection_target_id": "articles"}}

    def test_each_tool_declares_exact_scope_and_all_risk_annotations(self):
        for tool in articles.TOOLS:
            self.assertEqual(tool["securitySchemes"], [{"type": "oauth2", "scopes": [articles.TOOL_SCOPES[tool["name"]]]}])
            for key in ("readOnlyHint", "destructiveHint", "openWorldHint"):
                self.assertIsInstance(tool["annotations"][key], bool)
        publish = next(tool for tool in articles.TOOLS if tool["name"] == "publish_article")
        self.assertFalse(publish["annotations"]["readOnlyHint"])
        self.assertTrue(publish["annotations"]["destructiveHint"])
        self.assertTrue(publish["annotations"]["openWorldHint"])

    def test_legacy_or_revoked_grant_never_reaches_owned_company_or_operation(self):
        with patch.object(articles, "valid_grant", side_effect=PermissionDenied("scope missing")) as check, \
             patch.object(articles, "company_for") as company, patch.object(articles.operations, "start") as start:
            with self.assertRaises(PermissionDenied):
                articles.call_tool(self.principal, "generate_article", self.generate)
        check.assert_called_once_with("grant-1", scope="article:generate")
        company.assert_not_called()
        start.assert_not_called()

    def test_foreign_company_cannot_reach_any_service(self):
        with patch.object(articles, "valid_grant", return_value=self.principal), \
             patch.object(articles, "company_for", side_effect=PermissionDenied("foreign")), \
             patch.object(articles.operations, "draft") as draft:
            with self.assertRaises(PermissionDenied):
                articles.call_tool(self.principal, "get_article_draft", {"companyId": str(uuid4()), "runId": "run-1"})
        draft.assert_not_called()

    def test_generate_has_mandatory_price_and_identity(self):
        # Whether an article needs a reviewed website depends on the startup, so mcp_operations.start decides that.
        for key in ("expectedCostPoints", "idempotencyKey"):
            value = deepcopy(self.generate)
            value.pop(key)
            with self.subTest(key=key), patch.object(articles, "valid_grant") as grant:
                with self.assertRaises(ValidationError):
                    articles.call_tool(self.principal, "generate_article", value)
                grant.assert_not_called()

    def test_invalid_scalar_and_nested_inputs_are_rejected_before_authority(self):
        cases = [{**self.generate, "expectedCostPoints": True}, {**self.generate, "expectedCostPoints": 6.5},
            {**self.generate, "expectedCostPoints": -1}, {**self.generate, "idempotencyKey": "retry-later"},
            {**self.generate, "topic": "x" * 501}, {**self.generate, "publish": True},
            {**self.generate, "websiteConnection": {"website_connection_id": str(uuid4()), "connection_generation": True}},
            {**self.generate, "websiteConnection": {**self.generate["websiteConnection"], "github_token": "synthetic-denied"}},
            {**self.generate, "editorialBrief": {"audience_id": "custom", "approved": True}}]
        for value in cases:
            with self.subTest(value=value), patch.object(articles, "valid_grant") as grant:
                with self.assertRaises(ValidationError):
                    articles.call_tool(self.principal, "generate_article", value)
                grant.assert_not_called()

    def test_research_selection_requires_matching_catalog_version(self):
        value = {"companyId": self.company_id, "requestedTopicCount": 4, "expectedCostPoints": 4,
                 "idempotencyKey": str(uuid4()), "preferredAudienceId": "audience-1"}
        with patch.object(articles, "valid_grant") as grant:
            with self.assertRaises(ValidationError):
                articles.call_tool(self.principal, "research_article_topics", value)
        grant.assert_not_called()

    def test_direct_edits_cannot_authorize_waivers_ai_images_or_publication(self):
        value = {"companyId": self.company_id, "runId": "run-1", "expectedRevision": "revision-1", "idempotencyKey": str(uuid4()),
                 "textEdits": [{"fieldId": "title", "originalValue": "Old", "value": "New"}]}
        for extra in ({"waivedComments": []}, {"action": "approve"}, {"commentIds": [str(uuid4())]}, {"regenerateImage": True}):
            with self.subTest(extra=extra), self.assertRaises(ValidationError):
                articles.call_tool(self.principal, "revise_article_draft", {**value, **extra})

    def test_private_tool_routes_use_restricted_services_and_return_only_draft_data(self):
        identity = {"companyId": self.company_id, "runId": "run-1"}
        args = {**identity, "expectedRevision": "r1", "idempotencyKey": str(uuid4()),
                "textEdits": [{"fieldId": "title", "originalValue": "Before", "value": "After"}]}
        snapshot = {**identity, "revision": "r1", "workerState": "private", "reviewUrl": "https://example.test/review",
                    "articleExport": {"markdown": "# Before", "status": "ready", "media": ["private"]},
                    "fields": [{"id": "title", "kind": "text", "value": "Before", "path": "private"},
                               {"id": "private", "kind": "text", "protected": True}]}
        with (patch.object(articles, "client_is_directory_app", return_value=True),
              patch.object(articles, "valid_grant", return_value=self.principal),
              patch.object(articles, "company_for", return_value=self.company),
              patch.object(articles.operations, "private_article_drafts", return_value={"drafts": []}) as listing,
              patch.object(articles.operations, "draft", return_value=snapshot) as read,
              patch.object(articles.operations, "revise", return_value={**snapshot, "revision": "r2"}) as save):
            articles.call_tool(self.principal, "list_articles", {"companyId": self.company_id, "limit": 1})
            listing.assert_called_once_with(self.principal.user, self.company, limit=1)
            draft = articles.call_tool(self.principal, "get_article_draft", identity)
            read.assert_called_once_with(self.principal.user, self.company, "run-1", private_only=True)
            self.assertEqual(draft, {**identity, "revision": "r1", "reviewUrl": snapshot["reviewUrl"],
                "articleExport": {"markdown": "# Before", "status": "ready"},
                "fields": [{"id": "title", "value": "Before"}]})
            result = articles.call_tool(self.principal, "revise_article_draft", args)
            save.assert_called_once_with(self.principal.user, self.company, args, private_only=True)
            self.assertEqual(result, {**identity, "revision": "r2", "reviewUrl": snapshot["reviewUrl"]})

    def test_private_article_media_is_removed_without_modifying_worker_data(self):
        media = "https://firebasestorage.googleapis.com/v0/b/demo/o/mlai_user%3A42%2Fcup.jpg?alt=media&token=example"
        reference = "[Source](https://example.org/guide)"
        snapshot = {"revision": "r1", "previewPending": True, "reviewUrl": "https://chat.mlai.au/review",
                    "articleExport": {"status": "ready", "media": [{"url": media}],
                                      "markdown": f"# Coffee\n\n![Milk choices]({media})\n\nKeep this paragraph.\n{reference}"},
                    "fields": [{"id": "p", "kind": "text", "value": "Keep this paragraph."},
                               {"id": "caption", "kind": "text", "value": media},
                               {"id": "unsafe", "label": media, "kind": "text", "value": "x"}]}
        original = deepcopy(snapshot)
        with patch.object(articles.operations, "draft", return_value=snapshot):
            read = articles._private_tool(self.principal.user, self.company, "get_article_draft", {"runId": "run-1"})
        self.assertEqual(snapshot, original)
        self.assertEqual(read["articleExport"]["markdown"], f"# Coffee\n\nMilk choices\n\nKeep this paragraph.\n{reference}")
        self.assertEqual(read["fields"], [{"id": "p", "value": "Keep this paragraph."}])
        self.assertEqual(read["reviewUrl"], snapshot["reviewUrl"])
        self.assertTrue(read["previewPending"])
        self.assertNotIn("token=", str(read))
        self.assertNotIn("mlai_user", str(read))

    def test_private_article_omits_alternate_link_forms_and_unsafe_titles(self):
        for line in (
            "![Cup][photo]\n[photo]: https://images.example.org/cup?token=EXAMPLE",
            '<img alt="Cup" src="https://storage.googleapis.com/a/mlai_user%3A42/EXAMPLE">',
            '<source srcset="https://cdn.invalid/x?size=2&amp;sig=EXAMPLE">',
            "[View](https://example.org/image?X-Amz-Signature=EXAMPLE)",
            "https%253A%252F%252Fstorage.googleapis.com%252FEXAMPLE",
            "https://example.org/image?alt=media&amp;%74oken%3DEXAMPLE",
            "content-factory%2Fmlai_user%253A42%2FEXAMPLE",
            "https://firebasestorage.googleapis.com/o/EXAMPLE",
            "![Cup](https://cdn.invalid/a?token=EXAMPLE)",
        ):
            with self.subTest(line=line):
                value = {"articleExport": {"status": "ready", "markdown": f"Before\n{line}\nAfter"}}
                result = articles.private_drafts.article_result(value)
                self.assertNotIn("EXAMPLE", str(result))
                self.assertIn("Before", str(result))
                self.assertIn("After", str(result))
        title = "Coffee https://storage.googleapis.com/EXAMPLE"
        with patch.object(articles.operations, "private_article_drafts",
                          return_value={"drafts": [{"title": title, "runId": "run-1"}]}) as listing:
            result = articles._private_tool(self.principal.user, self.company, "list_articles", {})
        self.assertNotIn("EXAMPLE", str(result))
        self.assertEqual(result["drafts"][0]["runId"], "run-1")
        self.assertEqual(listing.return_value["drafts"][0]["title"], title)

    def test_private_article_preserves_exact_safe_fields_and_withholds_unready_content(self):
        text = "Café trials — [source](https://example.org/guide?lang=en&part=2)\r\n"
        field = {"id": "body", "value": text, "required": True, "label": "Paragraph"}
        snapshot = {"articleExport": {"status": "ready", "markdown": text},
                    "fields": [{"kind": "text", **field}]}
        result = articles.private_drafts.article_result(snapshot)
        self.assertEqual(result["fields"], [field])
        self.assertEqual(result["articleExport"]["markdown"], text)
        snapshot["articleExport"]["status"] = "unavailable"
        self.assertEqual(articles.private_drafts.article_result(snapshot), {"articleExport": {"status": "unavailable"}})

    def test_private_edits_cannot_write_or_echo_withheld_links(self):
        for key in ("originalValue", "value", "fieldId"):
            edit = {"fieldId": "text", "originalValue": "Before", "value": "After",
                    key: "https://cdn.invalid/image?token=EXAMPLE"}
            with self.subTest(key=key), patch.object(articles.operations, "revise") as revise:
                with self.assertRaises(APIException) as caught:
                    articles._private_tool(self.principal.user, self.company, "revise_article_draft", {"textEdits": [edit]})
                revise.assert_not_called()
                self.assertNotIn("EXAMPLE", str(caught.exception.detail))

    def test_private_worker_errors_redact_operation_details_without_masking_authentication(self):
        args = {"companyId": self.company_id, "runId": "run-1"}
        diagnostic = {"detail": "private", "review": {"workerSecret": "private"}}
        with (patch.object(articles, "client_is_directory_app", return_value=True),
              patch.object(articles, "valid_grant", return_value=self.principal),
              patch.object(articles, "company_for", return_value=self.company),
              patch.object(articles.operations, "draft") as read):
            for error in (articles.operations.ArticleOperationError(diagnostic), APIException(diagnostic),
                          ValidationError(diagnostic), ValueError("private workerSecret")):
                with self.subTest(error=type(error)), self.assertRaises(APIException) as caught:
                    read.side_effect = error
                    articles.call_tool(self.principal, "get_article_draft", args)
                self.assertNotIn("workerSecret", str(caught.exception.detail))
            read.side_effect = PermissionDenied("No longer an owning founder.")
            with self.assertRaises(PermissionDenied):
                articles.call_tool(self.principal, "get_article_draft", args)

    def test_start_passes_only_current_principal_and_owned_company_to_service(self):
        fresh = SimpleNamespace(user=SimpleNamespace(pk=2), grant=self.principal.grant)
        with patch.object(articles, "valid_grant", return_value=fresh), patch.object(articles, "company_for", return_value=self.company) as owner, \
             patch.object(articles.operations, "start", return_value={"runId": "run-2"}) as start:
            self.assertEqual(articles.call_tool(self.principal, "generate_article", self.generate), {"runId": "run-2"})
        owner.assert_called_once_with(fresh.user, self.company_id, fresh.grant)
        start.assert_called_once_with(fresh.user, self.company, self.generate, research=False, stock_images_only=False)

    def test_article_started_from_claude_asks_for_stock_images_only(self):
        for client, expected in (("Claude", True), ("ChatGPT", False)):
            with self.subTest(client=client), patch.object(articles, "valid_grant", return_value=self.principal), \
                 patch.object(articles, "company_for", return_value=self.company), \
                 patch("startup_updates.mcp.oauth.client_for", return_value={"client_name": client}), \
                 patch.object(articles.operations, "start", return_value={"runId": "run-3"}) as start:
                articles.call_tool(self.principal, "generate_article", self.generate)
            self.assertEqual(start.call_args.kwargs["stock_images_only"], expected)
