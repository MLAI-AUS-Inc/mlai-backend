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


def pulse_available(app_id):
    """A private agent can keep its connected picture when Pulse delivery is paused."""
    return (app_id in PERSONAL_APP_IDS and getattr(settings, "PULSE_AGENT_CHAT_REPLY_SAVE_ENABLED", False)
            and app_id not in getattr(settings, "PULSE_AGENT_APPS_DISABLED", ()))


def pulse_fields(app_id, fields):
    """Describe the qualified private route without exposing room or connector secrets."""
    mode = fields.get("native_link_mode")
    transport = {"private_inbox": "inbox", "grok_routine": "routine"}.get(mode, "direct")
    if not pulse_available(app_id):
        reason = "Drafting is paused for this agent"
    elif fields.get("native_link_state") == "reconnect_required":
        reason = "Reconnect in Apps & agents"
    elif mode == "private_inbox" and not fields.get("native_inbox_paired"):
        reason = "Finish pairing in Apps & agents"
    elif not fields.get("native_pulse_binding_revision"):
        reason = "No connected drafting channel"
    else:
        reason = None
    return {"native_pulse_available": reason is None, "native_pulse_delivery": transport,
            "native_pulse_unavailable_reason": reason}
