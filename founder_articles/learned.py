"""What a founder wants in every article, learned from what they asked for in earlier ones.

They read these rules in the app and can take each one back. The writer is told the same ones.
"""
from __future__ import annotations

from typing import Dict, List

MOST = 12        # As many as the writer reads.


def rules(organization) -> List[Dict[str, str]]:
    """The rules that hold for the next article of a startup, the newest first."""
    from content_factory.models import ContentFactoryHealingPromotionState, ContentFactoryHealingRecord
    from content_factory.vibe_marketing_views import _serialize_learned_rule
    from founder_tools.services import normalize_company_domain

    learned = ContentFactoryHealingRecord.objects.filter(
        domain=normalize_company_domain(organization.domain), failure_kind="article_component_feedback",
        promotion_state=ContentFactoryHealingPromotionState.PROMOTED).order_by("-updated_at")
    shown = [_serialize_learned_rule(record) for record in learned[:MOST]]
    return [{"rule": rule["rule"], "component_type": rule["componentType"], "component_label": rule["componentLabel"]}
            for rule in shown if rule["rule"] and rule["scope"] != "one_off"]
