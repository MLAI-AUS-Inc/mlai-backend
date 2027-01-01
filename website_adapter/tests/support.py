"""A connected website, and a worker that calls the same addresses as Content Factory's."""
import base64
from contextlib import ExitStack
from datetime import timedelta
import json
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit
import uuid
import zlib

from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from community_chat.models import CommunityMemberProfile
from community_chat.tests.test_account_profiles import credentials_for
from content_factory.models import OrganizationContentConfig
from content_factory.website_models import WebsiteConnection
from founder_tools.models import VibeRaisingCompany, VibeRaisingProfile
from integrations import http_client
from integrations.models import GitHubInstallation
from organizations.models import Organization

from ..models import WebsiteChange, WebsiteJob, WebsiteSetup

KEY = "a-key-for-tests-only-0123456789abcdef"


def founder(login="ada-codes", installation="123", *, account_login="", **values):
    user = get_user_model().objects.create_user(email=f"founder-{uuid.uuid4().hex[:8]}@example.test", **values)
    GitHubInstallation.objects.create(user=user, installation_id=installation, github_user_name=login, account_login=account_login)
    return user


def startup(owner, domain="", name="Example Startup"):
    """A founder's startup, that has connected nothing yet."""
    organization = Organization.objects.create(name=name, domain=domain or f"{uuid.uuid4().hex[:8]}.example")
    if owner is None:
        return SimpleNamespace(organization=organization)
    profile, _ = VibeRaisingProfile.objects.get_or_create(user=owner, defaults={"role": VibeRaisingProfile.ROLE_FOUNDER})
    return VibeRaisingCompany.objects.create(profile=profile, organization=organization, name=name, domain=organization.domain)


def website(owner=None, *, ready=True, host="vercel", **values):
    """A founder's website on the new path, with saved steps unless it is not ``ready``."""
    organization = startup(owner).organization
    connection = WebsiteConnection.objects.create(**{
        "organization": organization, "authorized_by": owner, "repository_id": 42, "github_repo": "ada/site", "installation_id": "123",
        "branch": "main", "site_url": "https://example.test", **values})
    OrganizationContentConfig.objects.create(organization=organization, website_connection=connection, github_repo=connection.github_repo,
                                             github_installation_id=connection.installation_id)
    WebsiteSetup.objects.create(connection=connection, facts={"host": host}, method={"format": "mlai-method-1"} if ready else {},
                                method_version=1 if ready else 0)
    return connection


def packed(**files):
    """The files of a change as they are sent: their bytes by their Git name."""
    return base64.b64encode(zlib.compress(json.dumps({sha: base64.b64encode(data).decode() for sha, data in files.items()}).encode())).decode()


def unpacked(contents):
    return {sha: base64.b64decode(data) for sha, data in json.loads(zlib.decompress(base64.b64decode(contents) if isinstance(contents, str) else bytes(contents))).items()}


def change(kind=WebsiteChange.ARTICLE, **values):
    """A change as a worker sends it: one page of text, one picture."""
    def side(sha):
        return {"sha": sha, "mode": "100644"}

    return {"id": str(uuid.uuid4()), "kind": kind, "article_id": "" if kind == WebsiteChange.SETUP else "article-1", "article_version": "v1",
            "state": WebsiteChange.WAITING, "check": {"passed": True},
            "made": {"base_commit": "c0", "addresses": ["/blog/one"], "files": [
                {"path": "blog/one.md", "before": side("old"), "after": side("new"), "text": True},
                {"path": "blog/one.webp", "before": None, "after": side("picture"), "text": False}]},
            "contents": packed(old=b"before", new=b"after", picture=b"\x89picture"), **values}


class GitHub:
    """GitHub as our server sees it: one founder, the accounts where our app is installed, and the repositories in them. While
    it is open, all that our server asks GitHub comes here."""

    MAY = {"contents": "write", "pull_requests": "write", "metadata": "read", "checks": "read", "statuses": "read"}

    def __init__(self, login="ada-codes", installation="123"):
        self.login, self.installation, self.repositories, self.may, self.asked = login, installation, [], dict(self.MAY), []
        self.accounts, self.suspended = {installation: {"login": "ada", "type": "User"}}, set()
        self.signed_in, self.away, self.renewals = True, False, 0

    def also_in(self, installation, login):
        """An organisation that let our app in too."""
        self.accounts[installation] = {"login": login, "type": "Organization"}

    def repository(self, name, number=None, *, files=None, at="", **about):
        self.repositories.append({"id": number or 1000 + len(self.repositories), "full_name": name, "owner": {"login": name.split("/")[0], "type": "User"},
                                  "default_branch": "main", "archived": False, "homepage": "", "permissions": {"push": True}, "files": files or {},
                                  "at": at or self.installation, **about})
        return self.repositories[-1]

    def site(self, name="ada/site", number=None, *, homepage="https://banksia.example", **about):
        """One candidate with independent deployment and homepage evidence."""
        return self.repository(name, number, homepage=homepage, has_pages=True, **about)

    def __enter__(self):
        self.open = ExitStack()
        for each in (patch("integrations.http_client.request", self.request), patch("integrations.services.github_app._github_app_jwt", return_value="app"),
                     patch("integrations.services.slack.SlackService.send_dm")):
            self.open.enter_context(each)
        return self

    def __exit__(self, *failed):
        return self.open.__exit__(*failed)

    def request(self, method, address, *, json=None, data=None, headers=None, params=None, **_):
        self.asked.append((method, address))
        path = unquote(urlsplit(address).path).strip("/")
        key = (headers or {}).get("Authorization", "").rpartition(" ")[2]
        status, body = (502, {}) if self.away else self._answer(method, path, json or data or {}, key, (params or {}).get("page", 1))
        answer = http_client.requests.Response()
        answer.status_code, answer._content = status, body.encode() if isinstance(body, str) else _json(body)
        return answer

    def _in(self, installation, page):
        """The repositories that GitHub lists for one account, a hundred at a time."""
        there = [{key: value for key, value in each.items() if key not in ("files", "at")} for each in self.repositories if each["at"] == installation]
        return 200, {"total_count": len(there), "repositories": there[100 * (page - 1):100 * page]}

    def _answer(self, method, path, asked, key, page):
        if path == "login/oauth/access_token":
            if asked.get("grant_type") == "refresh_token":
                if asked["refresh_token"] != f"again-{self.renewals}":
                    return 200, {"error": "bad_refresh_token"}          # It works once. GitHub refuses with a 200.
                self.renewals += 1
            self.signed_in = True
            return 200, {"access_token": "of-the-founder", "refresh_token": f"again-{self.renewals}", "expires_in": 28800}
        if path == "installation/token":
            return 204, ""
        if path == "installation/repositories":
            return self._in(key.removeprefix("ghs_"), page)
        first, *more = path.split("/")
        if first == "user":
            return self._to_the_founder(more, page) if self.signed_in else (401, {"message": "Bad credentials"})
        if path == "app":
            return 200, {"permissions": self.MAY}
        if more[:1] == ["installations"]:
            number = more[1]
            if number not in self.accounts:
                return 404, {"message": "Not Found"}
            if more[2:] == ["access_tokens"]:
                if any(places and number not in places for places in map(self._places, (*asked.get("repository_ids", ()), *asked.get("repositories", ())))):
                    return 422, {"message": "There is at least one repository that does not exist or is not accessible to the parent installation."}
                return 201, {"token": f"ghs_{number}", "permissions": asked.get("permissions"), "expires_at": (timezone.now() + timedelta(minutes=59)).isoformat()}
            return 200, {"id": int(number), "permissions": self.may, "suspended_at": timezone.now().isoformat() if number in self.suspended else None}
        if path.endswith("/pages"):
            site = next((each for each in self.repositories if path == f"repos/{each['full_name']}/pages" and each.get("has_pages")), None)
            if site:
                return 200, {"status": "built", "source": {"branch": site["default_branch"], "path": "/"},
                             "html_url": site.get("deployed_at", site["homepage"])}
        there = next((each for each in self.repositories if path in (f"repositories/{each['id']}", f"repos/{each['full_name']}")
                      or path.startswith((f"repos/{each['full_name']}/contents", f"repos/{each['full_name']}/collaborators/"))), None)
        if there is None:
            return 404, {"message": "Not Found"}
        if "/collaborators/" in path:
            return 200, {"permission": "write" if there["permissions"]["push"] else "read"}
        if "/contents" in path:
            name = path.partition("/contents")[2].strip("/")
            return (200, there["files"].get(name) or [{"name": each, "type": "file"} for each in there["files"]]) if not name or name in there["files"] else (404, {})
        return 200, {key: value for key, value in there.items() if key not in ("files", "at")}

    def _places(self, which):
        """The accounts that have this one, by its number or its short name. None for one that this test doesn't speak of."""
        return {each["at"] for each in self.repositories if which in (each["id"], each["full_name"].rpartition("/")[2])}

    def _to_the_founder(self, path, page):
        if not path:
            return 200, {"login": self.login, "id": 801}
        if path == ["installations"]:
            return 200, {"total_count": len(self.accounts), "installations": [{"id": int(each), "account": account, "permissions": self.may, "suspended_at": "now" if each in self.suspended else None} for each, account in self.accounts.items()]}
        return (403, {"message": "Suspended"}) if path[1] in self.suspended else self._in(path[1], page)


def _json(body):
    return json.dumps(body).encode()


class Worker:
    """Asks for work and reports, over HTTP."""

    def __init__(self, name="worker-1", key=KEY):
        self.name, self.key, self.http = name, key, Client()

    def post(self, path, **body):
        return self.http.post(f"/api/v1/website-adapter/jobs/{path}", json.dumps({"worker": self.name, **body}), content_type="application/json",
                              **({"HTTP_X_API_KEY": self.key} if self.key else {}))

    def claim(self, *kinds):
        answer = self.post("claim/", kinds=list(kinds or WebsiteJob.KINDS))
        assert answer.status_code in (200, 204), answer.content
        return answer.json()["job"] if answer.status_code == 200 else None

    def beat(self, job, **body):
        return self.post(f"{job['id']}/beat/", **body)

    def finish(self, job, state, **body):
        return self.post(f"{job['id']}/finish/", state=state, **body)


class Written:
    """Stands in for the app that keeps a founder's articles. An edit gives an article another version."""

    def __init__(self):
        self.articles = []

    def write(self, title, version="v1", not_ready="", run=""):
        self.articles.append(SimpleNamespace(pk=uuid.uuid4(), title=title, version=version, not_ready=not_ready, run=run))
        return self.articles[-1]

    def of(self, organization):
        return _Rows(self.articles)

    def listed(self, organization):
        return [{"id": str(article.pk), "runId": article.run or None, "title": article.title} for article in self.articles]

    def not_ready(self, article):
        return article.not_ready

    def version(self, article):
        return article.version

    def reviewed(self, article, user, review, connection, setup):
        return True

    def package_of(self, article):
        return {"format": "mlai-article-2", "article_id": str(article.pk), "version": article.version, "title": article.title}


class _Rows(list):
    def order_by(self, *args):
        return self

    def select_for_update(self, **kwargs):
        return self

    def filter(self, pk__in):
        return [article for article in self if str(article.pk) in pk__in]


class App:
    """The chat app of one person, signed in, with one startup open."""

    def __init__(self, user, company):
        CommunityMemberProfile.objects.update_or_create(user=user, defaults={
            "status": CommunityMemberProfile.Status.APPROVED, "first_name": "Ada", "adult_confirmed_at": timezone.now(), "policy_version": "1"})
        self.company, self.http = company, APIClient()
        self.http.credentials(HTTP_AUTHORIZATION=f"Bearer {credentials_for(user).access_token}")

    def see(self, article=None):
        """Everything the screens show, or one article."""
        answer = self.http.get("/api/v1/my-startup/publishing", {"company_id": str(self.company.pk), **({"article": str(article.pk)} if article else {})})
        assert answer.status_code == 200, answer.content
        return answer.json()["articles"][str(article.pk)] if article else answer.json()

    def website(self):
        """What the screen about the website shows."""
        answer = self.http.get("/api/v1/my-startup/website", {"company_id": str(self.company.pk)})
        assert answer.status_code == 200, answer.content
        return answer.json()

    def say(self, **said):
        """Press a button there, or save what somebody wrote."""
        return self.http.post("/api/v1/my-startup/website", {"company_id": str(self.company.pk), **said}, format="json")

    def to_github(self, **asked):
        """Press Connect GitHub. The way there, for a browser that opens it once."""
        said = self.http.post("/api/v1/my-startup/website/github", {"company_id": str(self.company.pk), **asked}, format="json")
        assert said.status_code == 200, said.content
        return said.json()["authorizationUrl"]

    def connect(self, github, *, setup_action="install", way="", **asked):
        """Press Connect GitHub, let MLAI in there and come back. How the return says it went. ``setup_action`` is what
        GitHub calls it: a ``request`` waits for the owner of an organisation. ``way`` is one that an app got before."""
        browser = Client()
        sent = browser.get(way or self.to_github(**asked))
        assert sent.status_code == 302, sent.content
        there = parse_qs(urlsplit(sent["Location"]).query)
        with github:
            back = browser.get(reverse("github_callback"), {"code": "once", "state": there["state"][0], **(
                {} if asked.get("existing_installation") else {"setup_action": "request"} if setup_action == "request" else
                {"installation_id": github.installation, "setup_action": setup_action})})
        assert back.status_code == 302, back.content
        self.landed = back["Location"]
        return parse_qs(urlsplit(self.landed).query).get("github", [self.landed])[0]

    def repositories(self, github):
        """The list to choose from."""
        with github:
            return self.http.get("/api/v1/my-startup/website/repositories", {"company_id": str(self.company.pk)})

    def choose(self, github, repository, **said):
        """Pick one from the list."""
        with github:
            return self.say(repository=repository, **said)

    def press(self, *articles, page="", company=None, **said):
        """Publish these, in the version they have now."""
        return self.http.post("/api/v1/my-startup/publishing", {"company_id": str((company or self.company).pk), "articlesPage": page, "articles": [
            {"id": str(article.pk), "version": article.version} for article in articles], **said}, format="json")

    def leaving(self, article=None):
        """The ways out of the website, or of one article."""
        answer = self.http.get("/api/v1/my-startup/leaving", {"company_id": str(self.company.pk), **({"article": str(article.pk)} if article else {})})
        assert answer.status_code == 200, answer.content
        return answer.json()

    def leave(self, does, article=None, pages=None, company=None):
        """Take one, as somebody who read how many pages stop working."""
        seen = self.leaving(article) if pages is None else {}
        pages = next((way["pages"] for way in [*seen.get("ways", ()), seen.get("article")] if way and way["does"] == does), 0) if pages is None else pages
        return self.http.post("/api/v1/my-startup/leaving", {"company_id": str((company or self.company).pk), "does": does, "pages": pages,
                                                             **({"article": str(article.pk)} if article else {})}, format="json")


def later(**time):
    """Everything that waits, or is being worked on, was started this much longer ago."""
    back = timedelta(**time)
    for job in WebsiteJob.objects.all():
        WebsiteJob.objects.filter(pk=job.pk).update(not_before=job.not_before and job.not_before - back, lease_until=job.lease_until and job.lease_until - back)


def seconds_until(moment):
    return round((moment - timezone.now()).total_seconds())
