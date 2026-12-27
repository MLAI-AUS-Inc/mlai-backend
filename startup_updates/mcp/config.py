"""Explicit public URLs and rollout settings for the Valley MCP."""
import base64
import json
from urllib.parse import urlencode, urlsplit

from django.conf import settings
from django.core.cache import caches

SCOPES = frozenset({"startup:brief:read", "startup:draft:write"})
DOT_SCOPES = frozenset({"agent:mentions:listen", "agent:thread:read", "agent:thread:reply"})
DOT_MESSAGES_SCOPE = "agent:messages:send"
SOCIALS_SCOPE = "socials:schedule"
PROJECTS_READ_SCOPE = "projects:read"
PROJECTS_WRITE_SCOPE = "projects:write"
PROJECTS_ADMIN_SCOPE = "projects:admin"
PROJECTS_SCOPES = frozenset({PROJECTS_READ_SCOPE, PROJECTS_WRITE_SCOPE, PROJECTS_ADMIN_SCOPE})
PROJECTS_ADMIN_CONFIG_CACHE_KEY = "valley-mcp:projects-admin:config"
PROJECTS_ADMIN_GRANTS_CACHE_KEY = "valley-mcp:projects-admin:grants"
CAPABILITIES = (
    {"id": "pulse", "title": "Pulse updates", "description": "Read your startup brief and save private narrative drafts for founder review. Financial evidence remains server-owned.", "scopes": ["startup:brief:read", "startup:draft:write"]},
    {"id": "articles-read", "title": "Read articles", "description": "Read what can be written, Roo prices, existing drafts and run progress.", "scopes": ["article:read"]},
    {"id": "articles-generate", "title": "Research and generate articles", "description": "Start paid research or generation only after approving the quoted Roo cost.", "scopes": ["article:generate"]},
    {"id": "articles-edit", "title": "Edit article drafts", "description": "Revise private article drafts with revision conflict protection.", "scopes": ["article:draft:write"]},
    {"id": "articles-publish", "title": "Check article publishing", "description": "See where an article stands on your website and get the link where you publish it. Your AI can't publish for you.", "scopes": ["article:publish"]},
    {"id": "socials", "title": "Socials calendar", "description": "Your AI can read posts and schedule new ones for the accounts you choose. Posts go live automatically. It cannot move or cancel posts.", "scopes": [SOCIALS_SCOPE]},
    {"id": "projects-read", "title": "Read MLAI Projects", "description": "List teams, projects, workflow states, modules, labels, work items and item comments in selected Projects teams.", "scopes": [PROJECTS_READ_SCOPE]},
    {"id": "projects-write", "title": "Create and edit work items", "description": "Create, update, link and comment on work items in your selected Projects teams.", "scopes": [PROJECTS_WRITE_SCOPE]},
    {"id": "projects-admin", "title": "Manage project modules and labels", "description": "Create or update projects, modules and labels in selected Projects teams where you are a team admin.", "scopes": [PROJECTS_ADMIN_SCOPE]},
    {"id": "community-read", "title": "Read community messages", "description": "List, read and search only the channels you select and can currently access.", "scopes": ["community:read"]},
    {"id": "community-read-state", "title": "Mark channels read for me", "description": "After your agent catches you up, it can clear unread badges in your selected public channels, only up to what it showed you. Mentions stay unread unless you ask. You can undo for two minutes.", "scopes": ["community:read-state"]},
    {"id": "community-write", "title": "Send community messages", "description": "Post and reply in your selected channels with visible agent attribution.", "scopes": ["community:write"]},
    {"id": "personal-agent", "title": "Personal Dot in chat", "description": "Select the Dot you connected in Apps & agents. When you mention your Dot, context from that conversation may be sent to OpenAI, and people in that conversation can see its reply.", "scopes": sorted(DOT_SCOPES)},
    {"id": "personal-agent-messages", "title": "Let your Dot message people", "description": "Your Dot can post in channels and DMs you belong to, open DMs that always include you, and list your conversations. Up to 100 messages and 20 new DMs a day. Members who mute your Dot can't be messaged by it.", "scopes": [DOT_MESSAGES_SCOPE]},
)
ALL_SCOPES = frozenset(scope for item in CAPABILITIES for scope in item["scopes"])
STARTUP_IDENTITY_SCOPES = ("startup:brief:read", "article:read", "startup:draft:write", "article:generate", "article:draft:write", "article:publish")


def projects_mcp_admin_state():
    """Return the persisted admin toggle state for Projects MCP, or an empty dict."""
    try:
        value = caches["default"].get(PROJECTS_ADMIN_CONFIG_CACHE_KEY)
    except Exception:
        return {}
    return value if isinstance(value, dict) else {}


def projects_mcp_enabled():
    """Projects MCP honours an explicit admin override in cache, falling back to settings (off by default)."""
    state = projects_mcp_admin_state()
    if isinstance(state.get("enabled"), bool):
        return state["enabled"]
    return bool(getattr(settings, "MLAI_MCP_PROJECTS_ENABLED", False))


def mlai_url():
    """Return the explicit audience of the new MLAI server."""
    base = public_base()
    return base + "/mcp/mlai" if base else None


def socials_url():
    """Return the dedicated committee calendar audience, separate from the directory app."""
    base = public_base()
    return base + "/mcp/socials" if base else None


def is_mlai_resource(resource):
    """Use account consent and the MLAI feature gate for both MLAI audiences."""
    return bool(resource) and resource in (mlai_url(), socials_url())


def resource_scopes(resource):
    """Keep legacy grants confined to the original Pulse permissions."""
    if resource and resource == mcp_url():
        return SCOPES
    if resource and resource == socials_url():
        return frozenset({SOCIALS_SCOPE})
    if resource and resource == mlai_url():
        return ALL_SCOPES
    return frozenset()


def capability_catalog(scopes):
    """Describe only the capabilities requested by this OAuth client."""
    return [{**item, "scopes": [scope for scope in item["scopes"] if scope in scopes]}
            for item in CAPABILITIES if set(item["scopes"]) & set(scopes)]
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")


def public_base():
    value = str(getattr(settings, "VALLEY_MCP_PUBLIC_BASE_URL", "")).strip().rstrip("/")
    try:
        parsed = urlsplit(value)
        parsed.port
    except ValueError:
        return ""
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password or parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        return ""
    return value


def mcp_url():
    base = public_base()
    return base + "/mcp/valley" if base else None


def availability(resource=None):
    is_mlai = is_mlai_resource(resource)
    gate = "MLAI_MCP_ENABLED" if is_mlai else "VALLEY_MCP_ENABLED"
    if not getattr(settings, "COMMUNITY_CHAT_STARTUP_UPDATES_ENABLED", False) or not getattr(settings, gate, False):
        return False, "Agent connections are not enabled yet."
    if not public_base():
        return False, "Agent connections need a configured public server URL."
    backend = settings.CACHES.get("default", {}).get("BACKEND", "")
    if not settings.DEBUG and backend != "django.core.cache.backends.redis.RedisCache":
        return False, "Agent connections need a shared Redis cache."
    try:
        caches["default"].get("valley-mcp:availability")
    except Exception:
        return False, "Agent connections are temporarily unavailable."
    return True, None


# MLAI's published listing in Claude's connector directory (published 12 Dec 2026).
# The MLAI connector sends founders to these listings instead of a custom
# connector form; MLAI_MCP_CLIENT_INSTALL_URLS still overrides each one.
CLAUDE_DIRECTORY_URL = "https://claude.ai/plugins/id/plugin_01V3Yq6wyS4vXA1DCFauHV4J"
# The listing OpenAI approved on 25 Dec 2026, shared by ChatGPT and Codex.
OPENAI_DIRECTORY_URL = "https://chatgpt.com/plugins/plugin_asdk_app_6b1e6c3723a48191b8ac8ae13d330acd"


def client_catalog():
    unified = bool(getattr(settings, "MLAI_MCP_ENABLED", False))
    server_url = mlai_url() if unified else mcp_url()
    brand = "MLAI" if unified else "Valley"
    overrides = getattr(settings, "MLAI_MCP_CLIENT_INSTALL_URLS", {}) if unified else getattr(settings, "VALLEY_MCP_CLIENT_INSTALL_URLS", {})
    rows = []
    clients = (
        ("claude", "Claude", "https://claude.ai/customize/connectors"),
        ("codex", "Codex", "https://learn.chatgpt.com/docs/extend/mcp?surface=cli"),
        ("cursor", "Cursor", "https://cursor.com/docs/context/mcp"),
    )
    if unified:
        clients = (("chatgpt", "ChatGPT", "https://chatgpt.com/"), *clients)
    for key, name, setup in clients:
        override = overrides.get(key) if isinstance(overrides, dict) else None
        if not unified and key == "codex" and not override and isinstance(overrides, dict):
            # Existing deployments may have configured the shared OpenAI listing
            # under ChatGPT before the picker consolidated it into Codex.
            override = overrides.get("chatgpt")
        if unified and not override:
            override = {"claude": CLAUDE_DIRECTORY_URL, "chatgpt": OPENAI_DIRECTORY_URL,
                # One listing serves both OpenAI apps, so an override does too.
                "codex": (overrides.get("chatgpt") if isinstance(overrides, dict) else None) or OPENAI_DIRECTORY_URL}.get(key)
        raw = str(override or "")
        try:
            parsed = urlsplit(raw)
            parsed.port
            install = raw if parsed.scheme == "https" and parsed.netloc and not parsed.username and not parsed.password else None
        except ValueError:
            install = None
        method = "directory" if install else "settings"
        if not install and server_url and key == "claude":
            install = "https://claude.ai/customize/connectors?" + urlencode({"modal": "add-custom-connector", "connectorName": brand, "connectorUrl": server_url})
            method = "deeplink"
        if not install and server_url and key == "cursor":
            config = base64.b64encode(json.dumps({"url": server_url}, separators=(",", ":")).encode()).decode()
            install = "https://cursor.com/en-US/install-mcp?" + urlencode({"name": brand, "config": config})
            method = "deeplink"
        # Founder-facing steps: name the app and the buttons to press, and call
        # the URL the "connection link" as Chat's own-AI panel does. No
        # protocol words; the link itself is in "config".
        instructions = {
            "chatgpt": [
                "In ChatGPT Plugins, choose + then Add custom MCP server if your workspace allows it.",
                "Name it MLAI, paste the connection link, choose OAuth and install the custom plugin.",
                "Sign in to MLAI as an approved member and choose one startup. Select read access and any draft edits you need. Only the owning founder can access articles.",
                "In each new chat that should use MLAI, choose + and turn on MLAI.",
            ],
            "claude": [
                "Open Claude. The Valley connector is filled in for you; choose Add.",
                "If Claude asks how to register, choose Register automatically.",
                "Sign in to MLAI and choose your startup.",
            ],
            "cursor": [
                "Open Cursor and choose Install to add Valley.",
                "Choose Connect next to Valley, then sign in to MLAI and choose your startup.",
            ],
            "codex": [
                "Open Codex, go to Settings, and add a new connection.",
                "If Codex asks for a connection type, choose Streamable HTTP, then paste the Valley connection link.",
                "Save, restart Codex if it asks, then choose Authenticate to sign in to MLAI and choose your startup.",
            ],
        }[key]
        if key == "chatgpt" and install:
            instructions = ["Open MLAI’s listing in ChatGPT and choose Connect.",
                "Sign in to MLAI, choose one startup and allow monthly updates, so it can read the brief and save private drafts."]
        if key == "codex" and install:
            instructions = (["Open MLAI's listing and choose Connect. ChatGPT and Codex share it, so it then shows in Codex too.",
                "Sign in to MLAI, choose one startup and allow monthly updates, so it can read the brief and save private drafts."] if unified else
                ["Open Valley's listing in Codex and choose Install.", "Sign in to MLAI and choose your startup."])
        if key == "claude" and method == "directory":
            instructions = [
                "Open MLAI in Claude's connector directory and choose Connect.",
                "Sign in to MLAI, choose your startup, then choose what Claude can do.",
                "Added MLAI to Claude by hand before? Choose Connect on that one instead of adding it again.",
            ]
        instructions = [item.replace("Valley", brand) for item in instructions]
        rows.append({"id": key, "name": name, "installUrl": install, "setupUrl": setup,
            "method": method,
            "instructions": instructions,
            "config": {"url": server_url, "transport": "http"}})
    return rows
