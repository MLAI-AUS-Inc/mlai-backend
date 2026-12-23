"""A connected website, and a worker that calls the same addresses as Content Factory's."""
import base64
from datetime import timedelta
import json
from types import SimpleNamespace
import uuid
import zlib

from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone
from rest_framework.test import APIClient

from community_chat.models import CommunityMemberProfile
from community_chat.tests.test_account_profiles import credentials_for
from content_factory.models import OrganizationContentConfig
from content_factory.website_models import WebsiteConnection
from founder_tools.models import VibeRaisingCompany, VibeRaisingProfile
from integrations.models import GitHubInstallation
from organizations.models import Organization

from ..models import WebsiteChange, WebsiteJob, WebsiteSetup

KEY = "a-key-for-tests-only-0123456789abcdef"


def founder(login="ada-codes", installation="123", **values):
    user = get_user_model().objects.create_user(email=f"founder-{uuid.uuid4().hex[:8]}@example.test", **values)
    GitHubInstallation.objects.create(user=user, installation_id=installation, github_user_name=login)
    return user


def website(owner=None, *, ready=True, host="vercel", **values):
    """A founder's website on the new path, with saved steps unless it is not ``ready``."""
    organization = Organization.objects.create(name="Example Startup", domain=f"{uuid.uuid4().hex[:8]}.example")
    if owner:
        profile, _ = VibeRaisingProfile.objects.get_or_create(user=owner)
        VibeRaisingCompany.objects.create(profile=profile, organization=organization, name="Example Startup")
    connection = WebsiteConnection.objects.create(**{
        "organization": organization, "authorized_by": owner, "repository_id": 42, "github_repo": "ada/site", "installation_id": "123",
        "branch": "main", "site_url": "https://example.test", **values})
    OrganizationContentConfig.objects.create(organization=organization, website_connection=connection)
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
