"""Which repository holds a founder's website, going by GitHub's list and a few files at the top of the likeliest ones."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase

from integrations.services import github_app

from .. import likely

NOW = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)
ABOUT = {"domain": "tigertutor.example", "brand": "Tiger Tutor"}


def repository(name, pushed_at="2026-11-10T09:00:00Z", **about):
    """One of a founder's repositories, as GitHub lists it."""
    return {"id": len(name), "name": name, "full_name": f"tiger/{name}", "installationId": "1000001", "homepage": None, "pushed_at": pushed_at,
            "archived": False, "fork": False, "language": "TypeScript", "topics": [], **about}


def file(name):
    return {"name": name, "type": "file"}


class LikelyRepositories(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def ranked(self, *repositories, **more):
        return likely.rank_repositories(repositories, **ABOUT, now=NOW, **more)

    def test_what_github_s_list_says(self):
        ranked = self.ranked(
            repository("tiger-tutor-n8n", "2026-11-17T09:00:00Z", language="Python"),
            repository("marketing-site", "2026-10-01T09:00:00Z", homepage="https://www.tigertutor.example", topics=["nextjs"]),
            repository("tigertutor", "2025-01-10T09:00:00Z", language="Go"),
            repository("tigertutor-old-site", "2023-03-01T09:00:00Z", homepage="https://tigertutor.example", archived=True, language="HTML"),
            repository("nextjs-starter", "2026-11-18T09:00:00Z", fork=True),
            repository("infra", "2026-11-18T10:00:00Z", language="HCL"))
        self.assertEqual([each["fullName"].removeprefix("tiger/") for each in ranked],
                         ["marketing-site", "tigertutor", "tiger-tutor-n8n", "tigertutor-old-site", "infra", "nextjs-starter"])
        self.assertIn("homepage_matches_domain", ranked[0]["reasons"])
        self.assertIn("archived", ranked[3]["reasons"])
        self.assertIn("fork", ranked[-1]["reasons"])

    def test_the_settings_for_a_host_say_which_address_it_serves(self):
        files = {
            "tiger/web": {"": [file("package.json"), file("wrangler.jsonc"), {"name": "src", "type": "dir"}],
                          "wrangler.jsonc": '{"routes": [{"pattern": "tigertutor.example/*"}]}'},
            "tiger/landing": {"": [file("package.json"), file("CNAME"), file("vercel.json"), file("netlify.toml")],
                              "CNAME": "landing.nottigertutor.example\n", "vercel.json": '{"cleanUrls": true}', "netlify.toml": "[build]\n"}}
        both, read = [repository("web"), repository("landing", "2026-11-12T09:00:00Z")], []

        def reader(each, path):
            read.append((each["full_name"], path))
            return files[each["full_name"]].get(path)

        first = self.ranked(*both)
        self.assertEqual((first[0]["fullName"], first[0]["score"]), ("tiger/landing", first[1]["score"]), "the list alone doesn't tell them apart")
        hints = likely.host_config_hints(both, first, domain="https://tigertutor.example/", reader=reader)
        self.assertEqual(hints["tiger/web"], {"frameworkManifest": True, "domainInConfig": True, "configFile": "wrangler.jsonc"})
        self.assertFalse(hints["tiger/landing"]["domainInConfig"], "another address that ends the same isn't theirs")
        best = self.ranked(*both, hints=hints)[0]
        self.assertEqual(best["fullName"], "tiger/web")
        self.assertIn("domain_in_host_config", best["reasons"])
        self.assertEqual([path for name, path in read if name == "tiger/landing"], ["", "CNAME", "vercel.json", "netlify.toml"], "never more than three files")
        read.clear()
        self.assertEqual(likely.host_config_hints(both, first, domain="tigertutor.example", reader=reader), hints)
        self.assertEqual(read, [], "nothing is read twice until somebody changes the code")

    def test_only_the_five_likeliest_are_opened_and_none_that_was_put_away(self):
        many = [repository(f"tigertutor-{number}", archived=number < 2) for number in range(10)]
        opened = set()
        likely.host_config_hints(many, self.ranked(*many), domain=ABOUT["domain"], reader=lambda each, path: opened.add(each["name"]) or [])
        self.assertEqual(opened, {f"tigertutor-{number}" for number in range(2, 7)})

    def test_one_that_can_t_be_opened_only_stays_without_a_hint(self):
        def reader(each, path):
            raise RuntimeError("GitHub is away")

        one = repository("web")
        self.assertEqual(likely.host_config_hints([one], self.ranked(one), domain=ABOUT["domain"], reader=reader), {})

    def test_the_key_opens_one_repository_only_to_read_and_goes_back(self):
        def get(url, **request):
            return SimpleNamespace(status_code=200, content=b"tigertutor.example", text="tigertutor.example", json=lambda: [file("CNAME")])

        one = repository("web")
        with patch.object(github_app, "create_installation_access_token", return_value=SimpleNamespace(token="to-look")) as key, \
                patch("integrations.http_client.get", side_effect=get) as asked, patch("integrations.http_client.delete") as back:
            hints = likely.host_config_hints([one], self.ranked(one), domain=ABOUT["domain"])
        self.assertEqual(hints["tiger/web"]["configFile"], "CNAME")
        key.assert_called_once_with(installation_id="1000001", repository="tiger/web", permission_mode="read", use_cache=False, repository_id=one["id"])
        self.assertEqual([call.args[0] for call in asked.call_args_list],
                         ["https://api.github.com/repos/tiger/web/contents/", "https://api.github.com/repos/tiger/web/contents/CNAME"])
        back.assert_called_once()
        self.assertEqual(back.call_args.kwargs["headers"], {"Authorization": "Bearer to-look"})


class DeploymentAndRanking(SimpleTestCase):
    """C24. Ranking, project authority and actual hosting are different checks."""

    def test_no_subpath_collision_queries_credentials_or_unsafe_address(self):
        address = "https://example.test/Shop/"
        for bad in ("https://example.test/services", "https://example.test/shop", "https://example.test",
                    "https://example.test/Shop?token=hidden", "https://user@example.test/Shop/",
                    "https://example.test/%2fShop", "https://example.test/../Shop", "https://www.example.test/Shop"):
            self.assertFalse(likely.exact_address({"homepage": bad}, address))
        self.assertTrue(likely.exact_address({"homepage": "https://example.test/Shop"}, address))

    def test_a_matching_homepage_requires_built_deployment_at_the_same_host_path_and_branch(self):
        address = "https://example.test/studio"
        repo = repository("studio", homepage=address, has_pages=True, default_branch="main")
        baseline = {"html_url": address, "status": "built", "source": {"branch": "main", "path": "/"}}
        with patch("website_adapter.access.as_user") as query:
            for changed in ({"status": "building"}, {"html_url": "https://example.test/shop"},
                            {"source": {"branch": "next", "path": "/"}}, {"source": {"branch": "main", "path": "/docs"}}):
                query.return_value.json.return_value = {**baseline, **changed}
                self.assertFalse(likely.hosted_at(repo, address, "synthetic"))
            query.return_value.json.return_value = baseline
            self.assertTrue(likely.hosted_at(repo, address, "synthetic"))
            self.assertFalse(likely.hosted_at({**repo, "fork": True}, address, "synthetic"))
