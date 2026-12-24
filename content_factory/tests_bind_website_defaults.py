"""D-09: a folder that means the whole repository, and the default branch by its long name, are as if nothing was said."""
from unittest.mock import patch

from django.test import TestCase, override_settings

from .founder_journey_testing import ALL_P1_FLAGS_ON, make_named_legacy_org, make_new_journey_org
from .website_connections import bind_website
from .website_contract import WebsiteAuthorityError


@override_settings(**ALL_P1_FLAGS_ON)
class BindDefaultsTests(TestCase):
    def bind(self, built, *, repo="banksia/website", **said):
        found = {"repository_id": 4242 + built.organization.pk, "github_repo": repo, "installation_id": "45", "branch": "main"}
        with patch("content_factory.website_connections.verify_repository_access", return_value=found):
            return bind_website(built.config, user=built.owner, repo=repo, **said)

    def startups(self):
        """One of today, and one whose website was connected in the spring."""
        yield "new", make_new_journey_org(), {}
        older = make_named_legacy_org("vyavos")
        yield "from before", older, {"repo": older.connection.github_repo}

    def test_root_folder_spellings_mean_the_whole_repository(self):
        for number, folder in enumerate((".", "./", "/", " ./ ")):
            with self.subTest(folder=folder):
                self.assertEqual(self.bind(make_new_journey_org(), repo=f"banksia/website-{number}", app_root=folder).app_root, "")

    def test_the_default_branch_by_its_long_name(self):
        for name, built, said in self.startups():
            with self.subTest(name):
                connection = self.bind(built, branch="refs/heads/main", app_root="/", **said)
                self.assertEqual((connection.branch, connection.app_root), ("main", ""))

    def test_another_folder_and_another_branch_are_kept(self):
        connection = self.bind(make_new_journey_org(), app_root="apps/web", branch="staging")
        self.assertEqual((connection.app_root, connection.branch, connection.blockers), ("apps/web", "staging", []))

    def test_what_is_no_folder_and_no_branch_is_refused(self):
        for said, code in (({"app_root": "../else"}, "invalid_repository_path"), ({"branch": "a b"}, "invalid_repository_branch")):
            with self.subTest(said), self.assertRaises(WebsiteAuthorityError) as refused:
                self.bind(make_new_journey_org(), **said)
            self.assertEqual(refused.exception.code, code)
