"""What the writer reads about a startup before it researches or writes."""
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from content_factory.models import GeneratedComponent, OrganizationContentConfig, WebsiteDesignSnapshot
from founder_tools.models import VibeRaisingCompany
from organizations.models import Organization

API_KEY = "test-roo-key"
CONFIG_URL = "/api/content-factory/org/config/"


@override_settings(ROO_API_KEY=API_KEY)
class ContentFactoryOrgConfigTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.client.credentials(HTTP_X_API_KEY=API_KEY)
        self.organization = Organization.objects.create(name="MLAI", domain="mlai.au")
        self.config = OrganizationContentConfig.objects.create(organization=self.organization)

    def answer(self):
        response = self.client.get(CONFIG_URL, {"domain": self.organization.domain})
        self.assertEqual(response.status_code, 200)
        return response.data

    def saved(self, **values):
        OrganizationContentConfig.objects.filter(pk=self.config.pk).update(**values)

    def test_the_worker_hears_where_a_startup_s_readers_are(self):
        """It asks what people search for there. It asked for Australia whatever a startup said about itself."""
        self.assertEqual(self.answer()["country"], "AU")
        # Two founders may have added the same startup, and only one of them said where it is.
        VibeRaisingCompany.objects.create(organization=self.organization, name="MLAI")
        VibeRaisingCompany.objects.create(organization=self.organization, name="MLAI", location="Orchard Road, Singapore")
        self.assertEqual(self.answer()["country"], "SG")

    def test_the_writer_gets_the_byline(self):
        authors = [{"name": "Priya Nair", "role": "Head of Content", "bio": "Writes about enterprise RFP workflows.",
                    "avatarUrl": "https://cdn.example/priya.png",
                    "sameAs": [{"label": "LinkedIn", "href": "https://lnkd.in/priya"}]},
                   {"author": "Sam Donegan", "authorTitle": "Founder"}, {"name": ""}]
        self.saved(authors=authors, default_author_id="sam-donegan")
        answer = self.answer()
        self.assertEqual([author["id"] for author in answer["authors"]], ["priya-nair", "sam-donegan"])
        self.assertEqual((answer["default_author_id"], answer["default_author_name"]), ("sam-donegan", "Sam Donegan"))
        self.assertEqual(answer["default_author_profile"], {"personId": "sam-donegan", "name": "Sam Donegan", "role": "Founder"})
        # Nobody chosen: the first one signs.
        self.saved(default_author_id="")
        self.assertEqual(self.answer()["default_author_name"], "Priya Nair")

    def test_the_writer_only_reads(self):
        response = self.client.put(CONFIG_URL, {"domain": "mlai.au", "brand_name": "Somebody else"}, format="json")
        self.assertEqual(response.status_code, 405)
        self.config.refresh_from_db()
        self.assertFalse(self.config.brand_name)

    def test_it_still_reads_what_the_older_setup_saved(self):
        """Until the worker's own release, which stops asking for it."""
        target = {"target_id": "articles", "kind": "react_article_system", "content_path_pattern": "articles/{slug}.tsx"}
        self.saved(publish_targets=[target], default_publish_target_id="articles", visual_context={"pages": []},
                   article_system={"state": "existing", "directory_path": "articles", "confidence": "high"})
        GeneratedComponent.objects.create(
            organization=self.organization, name="ArticleCallout", content="export function ArticleCallout() {}", source="generated",
            import_statement="import { ArticleCallout } from '~/ArticleCallout'", metadata={"default_export": False})
        WebsiteDesignSnapshot.objects.create(organization=self.organization, is_active=True, design_spec_md="# Bold black type")

        answer = self.answer()

        self.assertEqual((answer["publish_targets"], answer["default_publish_target_id"], answer["visual_context"]),
                         ([target], "articles", {"pages": []}))
        self.assertEqual((answer["article_system"]["state"], answer["article_system"]["directory_path"]), ("existing", "articles"))
        self.assertEqual(answer["article_component_library"],
                         [{"name": "ArticleCallout", "source": "generated", "default_export": False,
                           "import_statement": "import { ArticleCallout } from '~/ArticleCallout'"}])
        self.assertEqual(answer["active_design_snapshot"]["design_spec_md"], "# Bold black type")
