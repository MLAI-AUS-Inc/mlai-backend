"""Products that connect a member's existing agent to one private MLAI conversation."""

from dataclasses import dataclass

from django.conf import settings


@dataclass(frozen=True)
class PrivateAgent:
    name: str
    company: str
    description: str
    consent_version: str
    home: str


PRIVATE_AGENTS = {
    "grok-bot": PrivateAgent("Grok Bot", "SpaceX", "Your existing Grok bots, each in its own chat.",
                             "grok-bot-private-dm-v1", "https://grok.com/bot"),
    "claude-duet": PrivateAgent("Claude Duet", "Anthropic", "New private messages with your personal Claude connector.",
                                "claude-duet-private-dm-v1", "https://claude.ai/duet"),
    "meta-muse": PrivateAgent("Muse", "Meta", "New private messages with your existing Muse.",
                              "meta-muse-private-dm-v1", "https://muse.ai/"),
}
PERSONAL_APP_IDS = ("openai-dot", *PRIVATE_AGENTS)
NATIVE_APP_IDS = (*PERSONAL_APP_IDS, "mlai-community")
PRIVATE_DM_SCOPE = "native:private-dm"


def private_dm_available(app_id, owner_id, community_id=None):
    """Require the native service and this owner's explicitly enabled provider bridge."""
    from . import bridge_signin, grok_routine_link, private_inbox_link
    return (app_id in PRIVATE_AGENTS and getattr(settings, "AGENT_RUNTIME_ENABLED", False)
            and getattr(settings, "AGENT_RUNTIME_NATIVE_ENABLED", False)
            and (private_inbox_link.available(app_id, owner_id, community_id)
                 or (app_id in bridge_signin.PROVIDERS and bridge_signin.enabled_for_owner(app_id, owner_id))
                 or (app_id == "grok-bot" and grok_routine_link.available_for_owner(owner_id, community_id))))
