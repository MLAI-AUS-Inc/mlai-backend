"""Resolve intake callbacks by the admitted lookup, never by the website host."""
from __future__ import annotations

import re

from founder_tools.models import VibeRaisingCompany
from founder_tools.website_address import parse, public_url, website_revision
from organizations.models import Organization
from rest_framework.exceptions import ValidationError
from workflow_runs.models import ContentFactoryRun

from .editorial_run_state import EditorialRunConflict
from .models import OrganizationContentConfig
from .saved_values import mapping
from .startup_first_profile import read_state


class IntakeSnapshotConflict(EditorialRunConflict):
    """A mismatched observation must not attach to any other active work."""

    allow_attachment = False

    def __init__(self):
        super().__init__("Website lookup scope changed")


def pin_snapshot(data, run):
    """Under the snapshot transaction, return the admitted organisation or None.

    The worker can report before our dispatch has returned its run ID. After
    first attachment, a public URL can have a different host from the tenant
    domain. After a correction another company can already own the old domain.
    Neither case can be scoped safely by ContentFactoryRun.save's host fallback.
    """
    incoming = mapping(data.get("run_request"))
    saved = mapping(getattr(run, "run_request", None))
    lookup_id = saved.get("intake_lookup_id") or incoming.get("intake_lookup_id")
    if not lookup_id and not re.fullmatch(r"first-profile:[0-9a-f]{32}:\d+", str(incoming.get("client_request_id"))):
        return None
    if (data.get("workflow") != "startup_autofill" or not isinstance(lookup_id, str)
            or not re.fullmatch(r"[0-9a-f]{32}", lookup_id)):
        raise IntakeSnapshotConflict()
    ids = list(OrganizationContentConfig.objects.filter(
        pillar_strategy__founder_first_profile__lookup__id=lookup_id).values_list("organization_id", flat=True)[:2])
    if len(ids) != 1:
        raise IntakeSnapshotConflict()
    org = Organization.objects.select_for_update().filter(pk=ids[0]).first()
    config = OrganizationContentConfig.objects.select_for_update().filter(organization=org).first() if org else None
    if not config:
        raise IntakeSnapshotConflict()
    state = read_state(org, config)
    lookup = mapping(state.get("lookup"))
    key = f"first-profile:{lookup_id}:{lookup.get('attempt')}"
    url = public_url(org, config)
    revision = website_revision(org, config)
    company_id = state.get("intakeCompanyId")
    if (not lookup.get("deliveries") or lookup.get("id") != lookup_id or not company_id
            or state.get("websiteRevision") != revision or state.get("publicUrl") != url
            or not VibeRaisingCompany.objects.filter(pk=company_id, organization=org, closed_at=None).exists()
            or state.get("runId") not in (None, "", key, data["run_id"])):
        raise IntakeSnapshotConflict()
    try:
        host = parse(url).host
    except ValidationError:
        raise IntakeSnapshotConflict() from None
    expected = {
        "intake_lookup_id": lookup_id, "client_request_id": key, "public_url": url,
        "website_revision": revision, "domain": host,
    }
    if (run and (run.organization_id != org.pk or run.workflow != "startup_autofill")
            or data.get("domain") not in (host, org.domain)):
        raise IntakeSnapshotConflict()
    # A sparse progress report may omit a field already attached to this
    # exact run. Neither a sparse report nor an explicit change can rebind it.
    if any(saved.get(field, incoming.get(field)) != value or incoming.get(field, value) != value
           for field, value in expected.items()):
        raise IntakeSnapshotConflict()
    if (run and saved.get("intake_lookup_id") != lookup_id
            or type(incoming.get("website_revision", revision)) is not int
            or str(incoming.get("company_id", company_id)) != company_id
            or str(incoming.get("organization_id", org.pk)) != str(org.pk)):
        raise IntakeSnapshotConflict()
    if run is None:
        # Do not create a second row if a transport timeout left the original
        # keyed by the dispatch token, or a concurrent callback won the race.
        prior = ContentFactoryRun.objects.select_for_update().filter(
            organization=org, workflow="startup_autofill", run_request__client_request_id=key).first()
        if prior and prior.run_id != data["run_id"]:
            if prior.run_id != key or mapping(prior.run_request).get("intake_lookup_id") != lookup_id:
                raise IntakeSnapshotConflict()
            from .dispatch_binding import bind_dispatch_token_run
            if not bind_dispatch_token_run(client_request_id=key, remote_run_id=data["run_id"]):
                raise IntakeSnapshotConflict()
    data["domain"] = org.domain
    data["run_request"] = {
        **incoming, **expected, "company_id": company_id, "organization_id": str(org.pk),
        "research_depth": "first_profile", "draft_mode": True, "persist": False,
    }
    return org
