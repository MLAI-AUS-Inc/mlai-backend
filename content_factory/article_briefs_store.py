"""Django persistence for private briefs. Never fall back to shared settings or a cache."""
from contextlib import contextmanager
from dataclasses import replace

from django.conf import settings

from founder_tools import membership, startup_team
from founder_tools.models import VibeRaisingCompany, VibeRaisingProfile
from organizations.models import Organization

from .article_briefs import BriefError, _not_found
from .models import PrivateArticleBrief


def locked_briefs(context, user, *, write=False):
    """Serialize access with startup closure, membership changes and concurrent edits."""
    return _briefs(context, user, write=write, locked=True)


def open_briefs(context, user):
    """The same checks for a page that only shows, without holding the startup's records.

    It waits for nobody and nobody waits for it. With the lock, a page waits
    for every background job and every other device of the startup, and can be
    the one that fails when two of them wait for each other. Never save
    anything from it: a command takes ``locked_briefs``, also to look first.
    """
    return _briefs(context, user, write=False, locked=False)


def _rows(manager, locked):
    return manager.select_for_update() if locked else manager


@contextmanager
def _briefs(context, user, *, write, locked):
    if (not startup_team._valid_user(user) or not context.organization or not context.company
            or context.profile and context.profile.user_id != user.pk):
        raise _not_found()
    try:
        with (startup_team._locked if locked else startup_team._seen)(context.organization) as (config, roster):
            profile = None
            if context.profile:
                profile = _rows(VibeRaisingProfile.objects, locked).get(
                    pk=context.profile.pk, user_id=user.pk, user__is_active=True)
            company = _rows(VibeRaisingCompany.objects, locked).get(
                pk=context.company.pk, organization_id=context.organization.pk, closed_at__isnull=True)
            org = company.organization
            if org.domain != context.organization.domain:
                raise _not_found()
            workspace = membership.shared_workspace(org)
            owner = None if workspace else startup_team._owner(org)
            founder = profile is not None and profile.role == VibeRaisingProfile.ROLE_FOUNDER
            if workspace:
                if workspace.pk != company.pk or not membership.has_membership(user, workspace):
                    raise _not_found()
            elif not profile or company.membership_policy != VibeRaisingCompany.LEGACY_ACCESS:
                raise _not_found()
            elif owner == user.pk:
                if not founder or company.profile_id != profile.pk:
                    raise _not_found()
            else:
                rights = startup_team._rights(user, org, roster) if startup_team.enabled() else frozenset()
                if ("write_articles" if write else "read") not in rights:
                    raise _not_found()
            strategy = getattr(config, "pillar_strategy", {})
            writable = (isinstance(strategy, dict) and (startup_team.KEY not in strategy or roster is not None)
                        and not (roster and roster.get("frozen")))
            if write and not writable:
                raise BriefError(403, "brief_read_only", "This startup is read only.")
            # Writing an article by invitation does not confer the founder's
            # discovery or first-card access. Recompute the role under lock.
            full_access = bool(workspace or (founder and owner == user.pk))
            current = replace(context, profile=profile, company=company, organization=org,
                              role="owner" if full_access else "member")
            one_off = settings.MY_STARTUP_ARTICLE_ONLY_READER_ENABLED and writable and full_access
            yield _ScopedBriefs(current, user.pk, config, one_off, locked)
    except (Organization.DoesNotExist, VibeRaisingCompany.DoesNotExist, VibeRaisingProfile.DoesNotExist):
        raise _not_found() from None


class _ScopedBriefs:
    """Only rows belonging to the authenticated author and this exact startup are addressable."""

    def __init__(self, context, owner_id, config, can_use_one_off, locked):
        self._context = context
        self._config = config
        self._is_locked = locked
        self._scope = {"owner_id": owner_id, "company_id": context.company.pk,
                       "organization_id": context.organization.pk}
        self.company_name = context.company.name
        self.can_use_one_off = can_use_one_off
        self.strategy = getattr(config, "pillar_strategy", {})

    @property
    def _rows(self):
        return PrivateArticleBrief.objects.filter(**self._scope)

    def active(self):
        return self._rows.filter(discarded_at__isnull=True).order_by("-saved_at", "pk")

    def active_count(self):
        return self.active().count()

    def rows(self, manager):
        """These rows, held until the session ends unless it is one that only shows."""
        return _rows(manager, self._is_locked)

    def find(self, **filters):
        return self.rows(self._rows).filter(**filters).first()

    def insert(self, **values):
        return PrivateArticleBrief.objects.create(**self._scope, **values)

    def replace(self, row, **values):
        values["revision"] = row.revision + 1
        affected = self._rows.filter(pk=row.pk, revision=row.revision, discarded_at__isnull=True).update(**values)
        if affected != 1:
            raise BriefError(409, "brief_changed", "Reload this brief before making changes.")
        for key, value in values.items():
            setattr(row, key, value)
        return row

    def resolve_selection(self, choice):
        if self._context.role != "owner":
            return None
        if choice["runId"] is not None:
            from .research_history import resolve_selection
            return resolve_selection(self._context, choice)
        # A first-card fallback has a deterministic ID and no search run or query.
        from . import content_first_article as card
        org = self._context.organization
        facts = card.profile_facts(self._context.company, org, self._config)
        audience = card.audience_for(org, self._config, facts)
        topic = next((item for item in card.description_topics(facts, audience)
                      if item["id"] == choice["candidateId"]), None)
        if not topic or card.repeats_existing_post(topic["title"], self._config):
            return None
        from founder_articles.runs import being_written
        from .topic_coverage import build_topic_coverage_memory, match_covered_topic
        memory = build_topic_coverage_memory(org, at_work=being_written(org))
        if match_covered_topic(keyword=topic["title"], memory=memory):
            return None
        return {**choice, "originalTitle": topic["title"], "query": None}

    def operations(self, brief_id):
        # Legacy operations have no authenticated brief binding. Never infer
        # an association from a matching title, active user or startup.
        return []
