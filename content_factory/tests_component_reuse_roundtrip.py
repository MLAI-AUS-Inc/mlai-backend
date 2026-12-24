"""Scan-speedup Phase 0: close the component-reuse round-trip.

Every prod scan regenerated all ~29 article components (~7-11 min) because the
org-config GET withheld the stored component rows and dropped the scan context
fingerprint, so content-factory's reuse decision could never see the prior
generation. These tests pin the two halves of the round-trip:

- scan_artifact_cache (context fingerprint) survives PUT -> GET
- the full stored component rows are returned ONLY when the scan hydration
  explicitly asks (include_component_reuse=1); the default response stays lean
  and never exposes them under `generated_components` (whose dormant
  render-pipeline consumers must not activate).
"""

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from content_factory.models import GeneratedComponent, OrganizationContentConfig
from organizations.models import Organization
from startup_updates.models import StartupProfile

API_KEY = "test-roo-key"
CONFIG_URL = "/api/content-factory/org/config"


@override_settings(ROO_API_KEY=API_KEY)
class ComponentReuseRoundTripTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.org = Organization.objects.create(name="Acme", domain="acme.com")
        self.config = OrganizationContentConfig.objects.create(
            organization=self.org, github_repo="acme/site"
        )

    def _get(self, **params):
        return self.client.get(CONFIG_URL, params, HTTP_X_API_KEY=API_KEY)

    def _put(self, payload):
        return self.client.put(CONFIG_URL, payload, format="json", HTTP_X_API_KEY=API_KEY)

    def _create_component(self, name="ArticleHeroHeader"):
        return GeneratedComponent.objects.create(
            organization=self.org,
            name=name,
            content=f"export default function {name}() {{ return null; }}",
            source="generated",
            import_statement=f"import {name} from '@/components/articles/{name}';",
            metadata={"supported_section_types": ["hero"]},
        )

    def test_scan_artifact_cache_round_trips(self):
        cache = {"context_fingerprint": "abc123", "artifact_reuse": {"components": "refreshed"}}
        # Cached repository artifacts require the same current website/source
        # authority as other scan writes, even though they grant no readiness.
        from .website_models import WebsiteConnection
        from .website_connections import contract_for
        denied=self._put({"domain":"acme.com","scan_artifact_cache":cache})
        self.assertEqual(denied.status_code,409)
        self.config.refresh_from_db();self.assertEqual(self.config.scan_artifact_cache,{})
        website=WebsiteConnection.objects.create(organization=self.org,github_repo="acme/site",
            repository_id=123,installation_id="45",branch="main",verified_sha="a"*40)
        self.config.website_connection=website;self.config.save(update_fields=["website_connection"])
        response = self._put({"domain": "acme.com", "scan_artifact_cache": cache,
            **contract_for(website),"source_sha":"a"*40})
        self.assertEqual(response.status_code, 200,response.data)

        fetched = self._get(domain="acme.com")
        self.assertEqual(fetched.status_code, 200)
        self.assertEqual(fetched.data["scan_artifact_cache"], cache)

    def test_reuse_inventory_requires_opt_in(self):
        self._create_component()
        response = self._get(domain="acme.com")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("component_reuse_inventory", response.data)
        # The dormant-consumer key must never carry the rows either.
        self.assertNotIn("generated_components", response.data)

    def test_reuse_inventory_returns_full_rows_when_requested(self):
        self._create_component("ArticleHeroHeader")
        self._create_component("QuoteBlock")

        response = self._get(domain="acme.com", include_component_reuse="1")
        self.assertEqual(response.status_code, 200)
        inventory = response.data["component_reuse_inventory"]
        self.assertEqual([item["name"] for item in inventory], ["ArticleHeroHeader", "QuoteBlock"])
        hero = inventory[0]
        self.assertIn("export default function ArticleHeroHeader", hero["content"])
        self.assertEqual(hero["source"], "generated")
        self.assertEqual(
            hero["import_statement"],
            "import ArticleHeroHeader from '@/components/articles/ArticleHeroHeader';",
        )
        self.assertEqual(hero["metadata"], {"supported_section_types": ["hero"]})

    def test_reuse_inventory_is_tenant_scoped(self):
        other_org = Organization.objects.create(name="Beta", domain="beta.com")
        OrganizationContentConfig.objects.create(organization=other_org, github_repo="beta/site")
        GeneratedComponent.objects.create(
            organization=other_org,
            name="BetaOnly",
            content="export default function BetaOnly() { return null; }",
            source="generated",
        )
        self._create_component("ArticleHeroHeader")

        response = self._get(domain="acme.com", include_component_reuse="true")
        self.assertEqual(response.status_code, 200)
        names = [item["name"] for item in response.data["component_reuse_inventory"]]
        self.assertEqual(names, ["ArticleHeroHeader"])


@override_settings(ROO_API_KEY=API_KEY)
class FoundersOwnWordsTests(TestCase):
    """The writer reads what the startup offers here. A new founder has no company overview yet."""

    TOURS = ("Harbour Kayaks runs guided kayak tours of Sydney Harbour.\n\nTours leave at nine every "
             "morning from Pier 4, and beginners are welcome.")

    def setUp(self):
        self.org = Organization.objects.create(name="Harbour Kayaks", domain="harbourkayaks.com")

    def _startup(self, domain="harbourkayaks.com"):
        response = APIClient().get(CONFIG_URL, {"domain": domain}, HTTP_X_API_KEY=API_KEY)
        self.assertEqual(response.status_code, 200)
        return response.data["startup"]

    def test_the_writer_gets_the_founders_description_beside_the_empty_overview(self):
        config = OrganizationContentConfig.objects.create(organization=self.org)
        StartupProfile.objects.create(organization=self.org, short_description=self.TOURS,
                                      target_audience="Visitors to Sydney")
        self.assertEqual(self._startup(), {
            "name": "Harbour Kayaks",
            "description": " ".join(self.TOURS.split()),
            "problem_solved": "",
            "target_audience": "Visitors to Sydney",
        })
        config.brand_name = "Harbour Kayaks Sydney"
        config.save(update_fields=["brand_name"])
        self.assertEqual(self._startup()["name"], "Harbour Kayaks Sydney")

    def test_a_website_address_is_no_name(self):
        self.org.name = "harbourkayaks.com"
        self.org.save(update_fields=["name"])
        StartupProfile.objects.create(organization=self.org, short_description=self.TOURS)
        self.assertEqual(self._startup()["name"], "")

    def test_nothing_is_made_up_without_a_description(self):
        self.assertEqual(self._startup(), {})
        StartupProfile.objects.create(organization=self.org, target_audience="Visitors to Sydney")
        self.assertEqual(self._startup(), {})

    def test_another_startups_words_never_reach_the_writer(self):
        other = Organization.objects.create(name="Pine Lodge", domain="pinelodge.com")
        StartupProfile.objects.create(organization=other, short_description="Cabins in the snow.")
        self.assertEqual(self._startup(), {})
