"""The address of an article's page: good for fifteen minutes, for one person and one article."""
from __future__ import annotations

from typing import NamedTuple, Optional
from urllib.parse import quote

from django.conf import settings
from django.core import signing
from django.utils.crypto import salted_hmac

from .models import Article

SALT = "founder-article-page-v1"
LIFETIME = 900


class Lease(NamedTuple):
    address: str
    key: str


def _key(token: str) -> str:
    """A word that only the page and the app that asked for it know, so that neither listens to anyone else."""
    return salted_hmac(SALT, token).hexdigest()[:40]


def issue(article: Article, *, user, company_id) -> Lease:
    token = signing.dumps({"article": str(article.pk), "user": user.pk, "company": str(company_id)}, salt=SALT, compress=True)
    return Lease(f"/api/v1/my-startup/article-page/{quote(token, safe='')}/", _key(token))


def redeem(token: str) -> Optional[tuple]:
    """The article and the page's key, when the address is still good and the person may still see the article."""
    from core.models import User

    try:
        grant = signing.loads(token, salt=SALT, max_age=LIFETIME)
        user = User.objects.filter(pk=grant["user"], is_active=True).first()
        article = Article.objects.select_related("organization").filter(pk=grant["article"]).first()
    except (signing.BadSignature, KeyError, TypeError, ValueError):
        return None
    if user is None or article is None or not may_read(user, grant.get("company"), article.organization_id):
        return None
    article.page_user_id = user.pk
    return article, _key(token)


def may_read(user, company_id, organization_id) -> bool:
    """Whether somebody still sees what belongs to a startup."""
    from founder_tools import membership, startup_team

    company = membership.companies_for_user(user).filter(pk=company_id).first()
    if company is None:
        context = startup_team.member_context(user, company_id, need="read")
        return context is not None and context.organization.pk == organization_id
    return company.organization_id == organization_id


def ancestors() -> str:
    """The apps that may show the page: those that may call this service at all, and the desktop app."""
    return " ".join(["'self'", *settings.CORS_ALLOWED_ORIGINS, "tauri:", "http://tauri.localhost", "https://tauri.localhost"])
