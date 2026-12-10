"""Small, allowlisted DTOs shared by owner preview and community readers."""
import copy
from startup_updates.disclosure import financial_chart, shared_update
from vibe_raising.views import _serialize_monthly_update

PUBLIC_FIELDS = (
    "id", "updateTitle", "monthSequence", "coverImage", "coverImageUrl", "revisionId", "revisionHash", "isoMonth", "month", "year", "publishedAt",
    "updateDate", "datePrecision", "firstPublishedAt",
    "startupOverview", "summary", "highlights", "challenges", "learnings", "next30Days", "asks",
    "metrics", "metricEvidence", "displayConfig", "financialChart", "financialHistory", "audienceVisibility", "evidenceStatus", "sharedWith", "commentsEnabled",
)


def update_payload(draft, *, published=False, community=False, user=None):
    """Never expose private evidence, source URLs or uploads to community readers."""
    value = _serialize_monthly_update(draft, published=published, shared=False, include_evidence=False)
    revision = draft.published_revision if published else draft.current_revision
    memo = getattr(revision, "structured_memo", None) if revision else getattr(draft, "structured_memo", None)
    memo = memo or {}
    if revision:
        for metric in memo.get("kpi_snapshot", []):
            evidence = value.setdefault("metricEvidence", {}).setdefault(metric.get("metric_key"), {})
            evidence.update({"label": metric.get("label"), "unit": metric.get("unit")})
    if community:
        history = memo.get("financial_history")
        if isinstance(history, dict):
            # Community readers see the founder's current cash/accrual choice too.
            from startup_updates.financial_history import reader_history
            history = reader_history(history, organization_id=draft.organization_id, month=draft.month)
        value = shared_update(value, metric_items=memo.get("kpi_snapshot"), financial_history=history)
        value = {key: copy.deepcopy(value.get(key)) for key in PUBLIC_FIELDS
            if key != "startupOverview" or key in value}
    else:
        # The owner-only branch uses the selected revision's private evidence,
        # even when its published memo omits financial metrics for disclosure.
        if revision:
            from startup_updates.monthly_snapshot_archive import logical_payload
            value["evidenceSnapshot"] = copy.deepcopy(logical_payload(revision.snapshot))
        if user is not None:
            from startup_updates.rewards import update_reward_receipt
            value["reward"] = update_reward_receipt(draft, user=user)
        value["financialChart"] = financial_chart(value, metric_items=memo.get("kpi_snapshot"))
        value["validation"] = copy.deepcopy(revision.validation) if revision else {"legacy_unverified": True}
        value["agentProvenance"] = copy.deepcopy(memo.get("_agent_provenance"))
        value["agentSources"] = copy.deepcopy(memo.get("_agent_sources", []))
        value["hasNewerDraft"] = bool(draft.published_revision_id and draft.current_revision_id != draft.published_revision_id)
        value["publishedRevisionId"] = draft.published_revision_id
        frozen_manual = (value.get("evidenceSnapshot") or {}).get("manual_sources") or {}
        value["manualSummary"] = memo.get("manual_summary") or frozen_manual.get("summary", "")
        value["manualDocumentIds"] = [str(item["id"]) for item in (memo.get("manual_documents") or frozen_manual.get("documents") or []) if item.get("id")]
        value["inputSources"] = list(memo["selected_input_sources"]) if "selected_input_sources" in memo else ((revision.snapshot.payload.get("source_providers") or []) if revision else [])
    from founder_tools.profile_fields import organization_branding
    # The id opens the startup's own page of updates the reader may see.
    value["startup"] = {"id": getattr(draft, "organization_id", None), "name": draft.organization.name, **organization_branding(draft.organization)}
    return value
