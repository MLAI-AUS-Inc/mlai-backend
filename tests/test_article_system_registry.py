from django.test import SimpleTestCase

from content_factory.article_system import normalize_article_system


class ArticleSystemTests(SimpleTestCase):
    def test_normalize_article_system_preserves_registry_metadata(self):
        article_system = normalize_article_system(
            {
                "state": "existing",
                "directory_path": "shared/lib/seo/public-pages.ts",
                "confidence": "high",
                "source": "scan",
                "system_type": "registry_driven_seo",
                "route_template": "/resources/guides/{slug}",
                "readiness": {
                    "structure_ready": True,
                    "mapping_ready": True,
                    "routing_ready": True,
                    "safety_ready": True,
                },
                "registry": {
                    "path": "shared/lib/seo/public-pages.ts",
                    "export_name": "PUBLIC_PAGES",
                },
                "diagnostics": {
                    "detection_score_breakdown": {"route_usage": 3},
                },
                "registry_selection_cache": {
                    "scope": "org_repo",
                    "selected_target_id": "registry_driven_seo_shared_lib_seo_public_pages_ts",
                },
                "observability": {
                    "fallback_reason": "",
                },
            }
        )

        self.assertEqual(article_system["system_type"], "registry_driven_seo")
        self.assertEqual(article_system["route_template"], "/resources/guides/{slug}")
        self.assertEqual(article_system["registry"]["export_name"], "PUBLIC_PAGES")
        self.assertTrue(article_system["readiness"]["safety_ready"])
        self.assertEqual(article_system["registry_selection_cache"]["scope"], "org_repo")
        self.assertIn("fallback_reason", article_system["observability"])
