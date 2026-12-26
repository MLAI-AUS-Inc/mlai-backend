"""P1.8 (IF-P1-10): an article is written without the website, whatever state that is in.

Its founder reads and changes it here, and one press puts it on the website later.
So neither the website, nor what a request says about its delivery, nor how long a
startup has been with us makes a difference to what the writer is asked for.
"""
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase, override_settings
from requests import RequestException

from founder_tools.services import FounderCompanyContext

from . import vibe_marketing_views as views
from .founder_journey_testing import ALL_P1_FLAGS_ON, NAMED_LEGACY_ORGS, _connect, make_named_legacy_org, make_new_journey_org
from .website_contract import CONNECTION_FIELDS

DRAFT = {"deliveryMode": "content_only", "deliveryModeConfirmed": True}
REPOSITORY = {"deliveryMode": "review_draft", "deliveryModeConfirmed": True, "deliveryModeExplicit": True}


def bound(connection):
    """What released apps say of a connected website: the one they saw."""
    return {"website_connection_id": str(connection.pk), "connection_generation": connection.generation}


class WhatTheWriterIsAskedForTests(TestCase):
    def asked(self, built, says):
        """The request that reaches the writer when this startup's founder asks for an article."""
        sent = []

        def accept(url, json=None, **kwargs):
            sent.append(json)
            return SimpleNamespace(status_code=202, content=b"fixture",
                                   json=lambda: {"run_id": json["client_request_id"], "status": "queued"})

        company = built.company
        with patch.object(views, "_charge_roo_points_for_article", return_value=(built.owner, None, {}, None)), \
             patch.object(views, "_refresh_article_editorial_payload", return_value=None), \
             patch.object(views, "_content_factory_remote_config", return_value={
                 "enabled": True, "base_url": "https://worker.invalid", "api_key_configured": True, "is_local_env": True}), \
             patch.object(views, "_content_factory_headers", return_value={}), \
             patch.object(views, "http_client") as http:
            http.RequestException = RequestException
            http.post.side_effect = accept
            response = views.start_article_generation(
                user=built.owner, data={"topic": "Street trees", **says},
                context=FounderCompanyContext(profile=company.profile, company=company, organization=built.organization))
        self.assertEqual((response.status_code, len(sent)), (202, 1), response.data)
        return sent[0]

    def assertADraftAndNothingElse(self, built, says):
        asked = self.asked(built, says)
        self.assertEqual((asked["delivery_mode"], asked["github_repo"]), ("content_only", ""))
        self.assertIs(asked["delivery_mode_explicit"], True)
        self.assertIs(asked["delivery_mode_confirmed"], True)
        self.assertFalse({*CONNECTION_FIELDS, "branch", "app_root", "resolved_delivery_mode"} & asked.keys())

    @override_settings(**ALL_P1_FLAGS_ON)
    def test_neither_the_website_nor_a_wish_for_it_makes_a_difference(self):
        for state in (None, "connected", "paused", "revoked"):
            for name, says in {"nothing": {}, "a default": {"deliveryMode": "content_only"}, "a draft": DRAFT, "the repository": REPOSITORY,
                               "the repository, resolved": {**DRAFT, "resolvedDeliveryMode": "review_draft"}}.items():
                with self.subTest(website=state, says=name):
                    built = make_new_journey_org()
                    if state:
                        connection, _ = _connect(built.organization, built.config, repo="example-new/website")
                        connection.state = state
                        connection.save(update_fields=["state"])
                        says = {**says, **bound(connection)}
                    self.assertADraftAndNothingElse(built, says)

    def test_the_five_from_before_write_the_same_way(self):
        for name in NAMED_LEGACY_ORGS:
            for marker in (True, False):
                for label, flags in (("none", {}), ("all P1 flags on", ALL_P1_FLAGS_ON)):
                    domain = f"{name.replace('_', '-')}-{marker}-{len(flags)}.example.test".lower()
                    with self.subTest(name=name, marker=marker, flags=label), override_settings(**flags):
                        built = make_named_legacy_org(name, marker=marker, domain=domain)
                        self.assertADraftAndNothingElse(built, {**REPOSITORY, **bound(built.connection)})
