"""The writer reads what a startup offers in the answer about its settings."""
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from content_factory.models import OrganizationContentConfig
from organizations.models import Organization
from startup_updates.models import StartupProfile

API_KEY = "test-roo-key"
CONFIG_URL = "/api/content-factory/org/config"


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
