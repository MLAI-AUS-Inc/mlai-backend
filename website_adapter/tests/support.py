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


def founder(login="ada-codes", installation="123", **values):
    user = get_user_model().objects.create_user(email=f"founder-{uuid.uuid4().hex[:8]}@example.test", **values)
    GitHubInstallation.objects.create(user=user, installation_id=installation, github_user_name=login)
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
    """GitHub as our server sees it: one founder, their repositories, and our app installed there. While it is open, all
    that our server asks GitHub comes here."""

    MAY = {"contents": "write", "pull_requests": "write", "metadata": "read", "checks": "read", "statuses": "read"}

    def __init__(self, login="ada-codes", installation="123"):
        self.login, self.installation, self.repositories, self.may, self.asked = login, installation, [], dict(self.MAY), []

    def repository(self, name, number=None, *, files=None, **about):
        self.repositories.append({"id": number or 1000 + len(self.repositories), "full_name": name, "owner": {"login": name.split("/")[0], "type": "User"},
                                  "default_branch": "main", "archived": False, "homepage": "", "permissions": {"push": True}, "files": files or {}, **about})
        return self.repositories[-1]

    def __enter__(self):
        self.open = ExitStack()
        for each in (patch("integrations.http_client.request", self.request), patch("integrations.services.github_app._github_app_jwt", return_value="app"),
                     patch("integrations.services.slack.SlackService.send_dm")):
            self.open.enter_context(each)
        return self

    def __exit__(self, *failed):
        return self.open.__exit__(*failed)

    def request(self, method, address, *, json=None, **_):
        self.asked.append((method, address))
        path = unquote(urlsplit(address).path).strip("/")
        status, body = self._answer(method, path, json or {})
        answer = http_client.requests.Response()
        answer.status_code, answer._content = status, body.encode() if isinstance(body, str) else _json(body)
        return answer

    def _answer(self, method, path, asked):
        if path == "login/oauth/access_token":
            return 200, {"access_token": "of-the-founder", "refresh_token": "again", "expires_in": 28800}
        if path == "installation/token":
            return 204, ""
        mine = f"installations/{self.installation}"
        shown = [{key: value for key, value in each.items() if key != "files"} for each in self.repositories]
        there = next((each for each in self.repositories if path in (f"repositories/{each['id']}", f"repos/{each['full_name']}")
                      or path.startswith(f"repos/{each['full_name']}/contents")), None)
        if there and "/contents" in path:
            name = path.partition("/contents")[2].strip("/")
            return (200, there["files"].get(name) or [{"name": each, "type": "file"} for each in there["files"]]) if not name or name in there["files"] else (404, {})
        return {"user": (200, {"login": self.login}), "user/installations": (200, {"total_count": 1, "installations": [{"id": int(self.installation)}]}),
                f"user/{mine}/repositories": (200, {"total_count": len(shown), "repositories": shown}),
                "app": (200, {"permissions": self.may}), f"app/{mine}": (200, {"id": int(self.installation), "permissions": self.may, "suspended_at": None}),
                f"app/{mine}/access_tokens": (201, {"token": "ghs_x", "permissions": asked.get("permissions"),
                                                    "expires_at": (timezone.now() + timedelta(minutes=59)).isoformat()}),
                }.get(path) or ((200, {key: value for key, value in there.items() if key != "files"}) if there else (404, {"message": "Not Found"}))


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

    def write(self, title, version="v1", not_ready=""):
        self.articles.append(SimpleNamespace(pk=uuid.uuid4(), title=title, version=version, not_ready=not_ready))
        return self.articles[-1]

    def of(self, organization):
        return _Rows(self.articles)

    def not_ready(self, article):
        return article.not_ready

    def version(self, article):
        return article.version

    def package_of(self, article):
        return {"format": "mlai-article-2", "article_id": str(article.pk), "version": article.version, "title": article.title}


class _Rows(list):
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

    def connect(self, github, *, setup_action="install", **sign_in):
        """Press Connect GitHub, let MLAI in there and come back. How the return says it went. ``setup_action`` is what
        GitHub calls it: a ``request`` waits for the owner of an organisation."""
        page = f"/my-startup/onboarding?step=repository&company_id={self.company.pk}"
        said = self.http.post("/api/v1/my-startup/vibe-marketing/github/connect", {
            "company_id": str(self.company.pk), "force_reconnect": True, "returnUrl": page, **sign_in}, format="json")
        assert said.status_code == 200, said.content
        browser = Client()
        sent = browser.get(said.json()["authorizationUrl"])
        assert sent.status_code == 302, sent.content
        there = parse_qs(urlsplit(sent["Location"]).query)
        with github:
            back = browser.get(reverse("github_callback"), {"code": "once", "state": there["state"][0], **(
                {} if sign_in.get("existing_installation") else {"setup_action": "request"} if setup_action == "request" else
                {"installation_id": github.installation, "setup_action": setup_action})})
        assert back.status_code == 302, back.content
        return parse_qs(urlsplit(back["Location"]).query).get("github", [back["Location"]])[0]

    def choose(self, github, repository):
        """Pick a repository from the list."""
        with github:
            return self.http.put("/api/v1/my-startup/vibe-marketing/github/repository", {"company_id": str(self.company.pk), "githubRepo": repository}, format="json")

    def press(self, *articles, page="", company=None):
        """Publish these, in the version they have now."""
        return self.http.post("/api/v1/my-startup/publishing", {"company_id": str((company or self.company).pk), "articlesPage": page, "articles": [
            {"id": str(article.pk), "version": article.version} for article in articles]}, format="json")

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
