"""Admission invariants that need no accounts or network."""
from itertools import product
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from . import reviewed_orders as orders
from .article_briefs import BriefError
from .reviewed_dispatch import matches
from .reviewed_inputs import digest, validate_scope
from .website_models import WebsiteConnection


class ReviewedOrderRules(SimpleTestCase):
    def test_independent_website_gates_and_legacy_connections(self):
        state = WebsiteConnection.State
        for first, all_gate, first_gate, new in product([False, True], repeat=4):
            with self.subTest(first=first, all=all_gate, first_only=first_gate, new=new), override_settings(
                    ARTICLES_FIRST_ARTICLE_REQUIRES_CONNECTED_WEBSITE=first_gate,
                    ARTICLES_REQUIRE_CONNECTED_WEBSITE=all_gate), patch(
                    "website_adapter.on_new_path", return_value=new), patch(
                    "website_adapter.before_writing", return_value=None) as before, patch(
                    "website_adapter.state_of") as status:
                connection = SimpleNamespace(organization_id=1, state=state.CONNECTED)
                config = SimpleNamespace(organization_id=1, website_connection=connection)
                required = all_gate or first and first_gate
                def check(eligible, value=config):
                    if required and not eligible:
                        with self.assertRaises(BriefError):
                            orders.require_site_for_writing(value, first=first)
                    else:
                        orders.require_site_for_writing(value, first=first)
                check(False, None)
                for expected in ("ready", "getting_ready", "we_are_on_it", "needs_you"):
                    status.return_value = {"state": expected}
                    for connection.state in (state.CONNECTED, state.PAUSED):
                        check(new or all_gate)
                for connection.state in (state.REVOKED, state.DISCONNECTED):
                    check(False)
                connection.state = state.CONNECTED
                for bad in ("leaving", "cannot", "unknown", "not_connected"):
                    status.return_value = {"state": bad}
                    check(not new and all_gate)
                before.return_value = {"words": "Disconnecting"}
                check(False)
                before.side_effect = RuntimeError("Unavailable")
                check(False)
                if not required:
                    before.assert_not_called()

    def test_quote_is_opaque_expires_and_binds_material_terms(self):
        binding = digest(["Startup", 42, "Private note", "one-off", {"price": 6}])
        token = orders._token(100, binding)
        review = SimpleNamespace(binding=binding, public={"allowed": True})
        self.assertNotIn(binding, token)
        with patch.object(orders, "_now", return_value=99):
            orders._verify(review, token)
            for changed in (None, False, "", "bad", "0." + "a"*300, token+"x", token.replace("100.", "110.")):
                with self.assertRaises(BriefError):
                    orders._verify(review, changed)
            review.binding = digest(["Startup", 43, "Private note", "one-off", {"price": 6}])
            with self.assertRaises(BriefError):
                orders._verify(review, token)
        with patch.object(orders, "_now", return_value=100), self.assertRaises(BriefError):
            review.binding = binding
            orders._verify(review, token)

    def test_scope_rejects_mixed_products_and_hidden_worker_or_payer_overrides(self):
        general = {"kind": "general", "market": {"country": "AU", "language": "en"}, "requestedTopicCount": 4}
        validate_scope("research", general)
        validate_scope("article", None)
        for changed in ({"seed": "unwanted"}, {"themeSlug": "unwanted"}, {"payer": "company"},
                        {"kind": "saved_theme"}, {"kind": "custom", "seed": ""}, {"market": {}},
                        {"kind": []}, {"requestedTopicCount": True}, {"requestedTopicCount": "4"}):
            with self.assertRaises(BriefError):
                validate_scope("research", {**general, **changed})
        for command, scope in (("article", general), ("picture", None), ("research", None)):
            with self.assertRaises(BriefError):
                validate_scope(command, scope)

    def test_contradictory_worker_reply_does_not_grant_authority(self):
        row = SimpleNamespace(organization=SimpleNamespace(domain="company.test"), client_request_id="one",
            payload={"endpoint": "discovery", "workflow": "auto_discovery", "request": {"requested_topic_count": 4}})
        self.assertTrue(matches(row, {"run_id": "real"}))
        for contradiction in ({"domain": "another.test"}, {"client_request_id": "two"},
                {"workflow": "article_generation"}, {"endpoint": "article"}, {"workflow": ["auto_discovery"]},
                {"runId": "another"}, {"run_id": 42},
                {"run_request": {"requested_topic_count": 8}}):
            self.assertFalse(matches(row, {"run_id": "real", **contradiction}))
