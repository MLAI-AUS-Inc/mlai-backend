"""One tool catalogue with audience and least-privilege boundaries."""
from copy import deepcopy

from rest_framework.exceptions import PermissionDenied, ValidationError

from . import muse_review, oauth, private_drafts, tools
from .config import STARTUP_IDENTITY_SCOPES, mcp_url, mlai_url, socials_url


def modules(resource):
    """Keep new tools off the legacy resource even if a token is malformed."""
    if resource and resource == socials_url():
        from . import socials
        return (socials,)
    if resource == mcp_url():
        return (tools,)
    if resource == mlai_url():
        from . import articles, community, socials
        return (tools, articles, community, socials)
    raise PermissionDenied("Choose an authorised MCP resource.")


def scopes_for(module):
    """Map every advertised tool to an explicitly enforced permission."""
    if module is tools:
        return {item["name"]: "startup:draft:write" if item["name"] == "save_narrative_draft" else "startup:brief:read" for item in tools.TOOLS}
    return module.TOOL_SCOPES


def effective_scope(module, name, principal):
    """Permit startup identity discovery for every selected startup capability."""
    if module is tools and name == "list_startups" and principal.grant["resource"] == mlai_url():
        return next((scope for scope in STARTUP_IDENTITY_SCOPES if scope in principal.grant["scopes"]), "startup:brief:read")
    return scopes_for(module)[name]


def _required(scope, private):
    """Use the same permission set for discovery, direct calls and reauthorisation."""
    if isinstance(scope, str):
        if private and scope in private_drafts.WRITE_REQUIRES:
            return [private_drafts.WRITE_REQUIRES[scope], scope]
        return [scope]
    return sorted(scope)


def hidden_names(principal):
    """Apply the same product limits to discovery and direct calls."""
    from . import catch_up
    hidden = frozenset() if catch_up.enabled() else catch_up.NAMES
    if principal.grant.get("socialCampaigns") is not True or principal.grant.get("reviewCalendar"):
        hidden = hidden | private_drafts.CAMPAIGN_TOOLS
    return hidden


def catalogue(principal):
    """Return granted tools with portable OAuth security metadata."""
    result = []
    private = oauth.client_is_directory_app(principal.grant)
    sandbox = isinstance(principal, muse_review.SandboxPrincipal)
    hidden = hidden_names(principal)
    from . import socials
    for module in modules(principal.grant["resource"]):
        if module is socials and not sandbox and not socials.has_access(principal):
            continue
        for item in module.TOOLS:
            if sandbox and item["name"] not in muse_review.TOOLS:
                continue
            if private and item["name"] not in (private_drafts.DIRECTORY_TOOLS | private_drafts.CAMPAIGN_TOOLS):
                continue
            scope = effective_scope(module, item["name"], principal)
            required = _required(scope, private)
            if not set(required) <= set(principal.grant["scopes"]) or item["name"] in hidden:
                continue
            value = private_drafts.definition(item) if private else deepcopy(item)
            if module is tools:
                value["description"] = tools.branded(value["description"], principal.grant["resource"])
            security = [{"type": "oauth2", "scopes": required}]
            value["securitySchemes"] = security
            value.setdefault("_meta", {})["securitySchemes"] = deepcopy(security)
            result.append(value)
    if not private and principal.grant["resource"] == mlai_url():
        from .native_agents import available_tools
        result.extend(available_tools(principal))
    for value in result:
        # MCP allows the display name in either place; Claude's directory reads annotations.title.
        if value.get("title"):
            value.setdefault("annotations", {}).setdefault("title", value["title"])
    return result


def call(principal, name, arguments):
    """Dispatch only within the token audience and recheck grants in the adapter."""
    if not isinstance(name, str):
        raise ValidationError("Use a supported tool name.")
    private = oauth.client_is_directory_app(principal.grant)
    if private and name not in (private_drafts.DIRECTORY_TOOLS | private_drafts.CAMPAIGN_TOOLS):
        raise ValidationError("This tool is unavailable on this MLAI connection.")
    if name in hidden_names(principal):
        raise ValidationError("This MLAI tool is not switched on yet.")
    if isinstance(principal, muse_review.SandboxPrincipal):
        # Consult the same scoped catalogue, but never dispatch to live adapters.
        if name not in {item["name"] for item in catalogue(principal)}:
            raise PermissionDenied("This test connection does not include that permission.")
        if name in {"get_social_calendar", "schedule_social_post"}:
            from . import review_calendar
            return review_calendar.call(principal.grant["id"], name, arguments)
        from . import muse_fixtures
        return muse_fixtures.call(principal.grant["id"], name, arguments)
    if principal.grant["resource"] == mlai_url():
        from . import native_agents
        if name in native_agents.TOOL_SCOPES:
            return native_agents.call_tool(principal, name, arguments)
    for module in modules(principal.grant["resource"]):
        mapping = scopes_for(module)
        if name in mapping:
            required = set(_required(effective_scope(module, name, principal), private))
            if not required <= set(principal.grant["scopes"]):
                raise PermissionDenied("Reconnect MLAI with permission for this capability.")
            return module.call_tool(principal, name, arguments)
    raise ValidationError("Unknown MCP tool for this connection.")


def required_scopes(resource, name, *, private=False):
    """Expose a tool's requested scopes for standards-based step-up challenges."""
    # Never prompt ordinary directory members to request a privileged scope.
    # Publishers opt in through a fresh, role-checked account selection.
    if not isinstance(name, str) or (private and name not in private_drafts.TOOLS):
        return []
    if resource == mlai_url():
        from .native_agents import TOOL_SCOPES
        if name in TOOL_SCOPES:
            return sorted(TOOL_SCOPES[name])
    for module in modules(resource):
        scope = scopes_for(module).get(name)
        if scope:
            return _required(scope, private)
    return []
