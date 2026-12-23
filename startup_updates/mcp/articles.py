"""Opt-in MLAI account and Articles tools over existing founder services."""
from __future__ import annotations

import re
from uuid import UUID

from rest_framework.exceptions import APIException, AuthenticationFailed, PermissionDenied, ValidationError

from content_factory import mcp_operations as operations
from content_factory.website_contract import WebsiteAuthorityError
from .oauth import client_is_claude, client_is_directory_app, company_for, valid_grant
from . import private_drafts


def object_schema(properties, required):
    """Create a strict object contract; tool inputs never become arbitrary proxies."""
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


COMPANY = {"type": "string", "format": "uuid", "description": "The UUID of a startup this connection is authorised for."}
RUN = {"type": "string", "minLength": 1, "maxLength": 200, "pattern": r"^[A-Za-z0-9][A-Za-z0-9._:-]*$"}
REQUEST_ID = {"type": "string", "format": "uuid", "description": "Stable UUID retained for transport retries; new content requires a new key."}
PRICE = {"type": "integer", "minimum": 0, "description": "Roo Points price explicitly accepted by the user from current articleCapabilities.prices."}
WEBSITE = object_schema({"website_connection_id": {"type": "string", "format": "uuid"},
    "connection_generation": {"type": "integer", "minimum": 1}, "repository_id": {"type": "integer", "minimum": 1},
    "connection_target_id": {"type": "string", "minLength": 1, "maxLength": 200}}, ["website_connection_id", "connection_generation", "connection_target_id"])
EDITORIAL = object_schema({
    "audience_id": {"type": "string", "minLength": 1, "maxLength": 200}, "audience_version": {"type": "integer", "minimum": 1},
    "conversion_intent": {"type": "string", "enum": ["offer", "none"]},
    "offer_id": {"type": ["string", "null"], "minLength": 1, "maxLength": 200}, "offer_version": {"type": ["integer", "null"], "minimum": 1},
    "no_offer_reason": {"type": ["string", "null"], "minLength": 1, "maxLength": 4000},
    "country": {"type": "string", "pattern": r"^[A-Z]{2}$"},
    "reader_task": {"type": "string", "minLength": 1, "maxLength": 4000},
    "distinct_contribution": {"type": "string", "minLength": 1, "maxLength": 4000},
    "acceptance_criteria": {"type": "array", "minItems": 1, "maxItems": 20, "items": {"type": "string", "minLength": 1, "maxLength": 4000}},
}, ["audience_id", "audience_version", "conversion_intent", "country", "reader_task", "distinct_contribution", "acceptance_criteria"])
REVIEW_IDENTITY = object_schema({
    "run_id": RUN, "run_generation": {"type": ["integer", "null"], "minimum": 0},
    "preview_url": {"type": "string", "minLength": 1, "maxLength": 4096},
    "commit_sha": {"type": "string", "pattern": r"^[a-fA-F0-9]{40}(?:[a-fA-F0-9]{24})?$"},
    "resume_generation": {"type": "integer", "minimum": 0},
    "quality_inputs_sha256": {"type": "string", "pattern": r"^[a-fA-F0-9]{64}$"},
}, ["run_id", "run_generation", "preview_url", "commit_sha", "resume_generation", "quality_inputs_sha256"])
DESTINATION = object_schema({"domain": {"type": "string", "minLength": 1, "maxLength": 255},
    "githubRepo": {"type": "string", "minLength": 1, "maxLength": 255},
    "publishTargetId": {"type": "string", "minLength": 1, "maxLength": 200}}, ["domain", "githubRepo", "publishTargetId"])


def _tool(name, title, description, properties, required, scope, *, write=False, public=False, external=False):
    return {"name": name, "title": title, "description": description,
            "inputSchema": object_schema({"companyId": COMPANY, **properties}, ["companyId", *required]),
            "annotations": {"readOnlyHint": not write, "destructiveHint": public, "idempotentHint": True,
                            "openWorldHint": public or external},
            "securitySchemes": [{"type": "oauth2", "scopes": [scope]}]}


TOOLS = [
    _tool("get_startup_account", "Get startup account and connections", "Read the authorised startup's connection readiness, current article setup and Roo balance/prices. Credentials are never returned. Startup selection is explicit per call and does not change the account's active startup.", {}, [], "startup:brief:read", external=True),
    _tool("get_article_capabilities", "Get article setup and prices", "Read the startup's current website and repository readiness, approved customer and offer choices, and Roo prices.", {}, [], "article:read", external=True),
    _tool("list_articles", "List startup articles", "List private drafts and article records owned by the authorised startup, with each article's current publishing status.", {"limit": {"type": "integer", "minimum": 1, "maximum": 50}}, [], "article:read"),
    _tool("get_article_run", "Check article or topic research progress", "Read an authorised run's stored status, current worker progress and research topic candidates.", {"runId": RUN}, ["runId"], "article:read"),
    _tool("get_article_draft", "Read current article draft", "Read the private markdown and editable review fields of an article draft's current revision. Superseded or pending drafts cannot be exported.", {"runId": RUN}, ["runId"], "article:read"),
    _tool("research_article_topics", "Research article topics", "Start paid article topic research after the user accepts the Roo quote (researchTopic price times requestedTopicCount). Requires only a startup domain. Retry the same idempotencyKey; results arrive asynchronously via get_article_run.", {
        "topic": {"type": "string", "minLength": 1, "maxLength": 500}, "context": {"type": "string", "maxLength": 10000},
        "requestedTopicCount": {"type": "integer", "minimum": 1, "maximum": 8},
        "preferredAudienceId": {"type": "string", "minLength": 1, "maxLength": 200},
        "expectedEditorialCatalogVersion": {"type": "integer", "minimum": 0},
        "expectedCostPoints": PRICE, "idempotencyKey": REQUEST_ID,
    }, ["requestedTopicCount", "expectedCostPoints", "idempotencyKey"], "article:generate", write=True, external=True),
    _tool("generate_article", "Generate a private article draft", "Generate an article for founder review after the user accepts the current article Roo quote. Rechecks current website, repository and editorial authority before charging. Does not approve or publish. Use the approved editorialCatalog choices and websiteConnection from get_article_capabilities, and leave websiteConnection out when none is returned; retain the UUID for retries.", {
        "topic": {"type": "string", "minLength": 1, "maxLength": 500}, "targetKeyword": {"type": "string", "minLength": 1, "maxLength": 500},
        "context": {"type": "string", "maxLength": 10000}, "editorialBrief": EDITORIAL,
        "websiteConnection": WEBSITE, "expectedCostPoints": PRICE, "idempotencyKey": REQUEST_ID,
    }, ["topic", "expectedCostPoints", "idempotencyKey"], "article:generate", write=True, external=True),
    _tool("revise_article_draft", "Revise private article text", "Apply text edits to the current private revision of an article draft. Each edit names the field and its original text, so a draft changed since it was read is not overwritten. Does not publish, change website setup or spend Roo Points.", {
        "runId": RUN, "expectedRevision": {"type": "string", "minLength": 1, "maxLength": 200}, "idempotencyKey": REQUEST_ID,
        "textEdits": {"type": "array", "minItems": 1, "maxItems": 100, "items": object_schema({
            "fieldId": {"type": "string", "minLength": 1, "maxLength": 255},
            "originalValue": {"type": "string", "maxLength": 100000}, "value": {"type": "string", "maxLength": 100000},
        }, ["fieldId", "originalValue", "value"])},
    }, ["runId", "expectedRevision", "idempotencyKey", "textEdits"], "article:draft:write", write=True),
    _tool("prepare_article_publication", "Check founder publication approval", "Read a draft's review identity, website destination and private founder review link. Publication needs the founder's own approval in MLAI Chat.", {"runId": RUN}, ["runId"], "article:publish"),
    _tool("publish_article", "Continue founder-approved article publication", "Continue publishing an article revision the startup's founder has already approved in MLAI Chat. Requires the matching review identity and current website destination. Opens or reuses the publication pull request; merging it stays with the founder.", {
        "runId": RUN, "reviewIdentity": REVIEW_IDENTITY, "destination": DESTINATION, "idempotencyKey": REQUEST_ID,
    }, ["runId", "reviewIdentity", "destination", "idempotencyKey"], "article:publish", write=True, public=True),
]
TOOL_SCOPES = {tool["name"]: tool["securitySchemes"][0]["scopes"][0] for tool in TOOLS}


def validate_input(value, schema, *, path="arguments"):
    """Validate this module's bounded JSON vocabulary at the transport boundary."""
    types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
    actual = "null" if value is None else "boolean" if isinstance(value, bool) else "integer" if isinstance(value, int) else "string" if isinstance(value, str) else "object" if isinstance(value, dict) else "array" if isinstance(value, list) else "unsupported"
    if actual not in types:
        raise ValidationError(f"{path} has an invalid type.")
    if value is None:
        return
    if "enum" in schema and value not in schema["enum"]:
        raise ValidationError(f"{path} has an unsupported value.")
    if actual == "object":
        if set(value) - schema["properties"].keys() or set(schema["required"]) - value.keys():
            raise ValidationError(f"{path} must contain the required supported fields only.")
        for key, item in value.items():
            validate_input(item, schema["properties"][key], path=f"{path}.{key}")
    if actual == "array":
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", 100):
            raise ValidationError(f"{path} has an invalid number of items.")
        for item in value:
            validate_input(item, schema["items"], path=path)
    if actual == "integer" and (value < schema.get("minimum", value) or value > schema.get("maximum", value)):
        raise ValidationError(f"{path} is outside the allowed range.")
    if actual == "string":
        if len(value) < schema.get("minLength", 0) or len(value) > schema.get("maxLength", 100000) or (schema.get("pattern") and not re.fullmatch(schema["pattern"], value)):
            raise ValidationError(f"{path} must be bounded supported text.")
        if schema.get("format") == "uuid":
            try:
                UUID(value)
            except ValueError as exc:
                raise ValidationError(f"{path} must be a UUID.") from exc


def _private_tool(user, company, name, arguments):
    """Project worker results and errors only after checking consent and validating the input."""
    try:
        if name == "get_startup_account":
            return operations.private_startup_readiness(user, company)
        if name == "list_articles":
            return private_drafts.article_list(
                operations.private_article_drafts(user, company, limit=arguments.get("limit", 20)))
        if name == "get_article_draft":
            return private_drafts.article_result(operations.draft(user, company, arguments["runId"], private_only=True))
        if name == "revise_article_draft":
            if any(not private_drafts.shareable(value) for edit in arguments["textEdits"] for value in edit.values()):
                raise ValueError("Private media cannot be edited through this connection.")
            return private_drafts.article_result(operations.revise(user, company, arguments, private_only=True), saved=True)
    except (AuthenticationFailed, PermissionDenied):
        raise
    except APIException as exc:
        # Configuration errors and worker refusals can include full review snapshots.
        detail = ("The draft changed or is not ready. Read the current private draft before editing."
                  if exc.status_code == 409 else "Could not complete this private draft request. Check the draft in MLAI Chat.")
        raise operations.ArticleOperationError({"detail": detail}, exc.status_code) from exc
    except (WebsiteAuthorityError, ValueError) as exc:
        raise ValidationError("Check the draft and the requested edits in MLAI Chat.") from exc
    raise ValidationError("This article operation is not available on a private draft connection.")


def _call_tool(principal, name, arguments):
    """Revalidate the current grant and founder-company scope on every operation."""
    tool = next((tool for tool in TOOLS if tool["name"] == name), None)
    if tool is None:
        raise ValidationError("Unknown MLAI article tool.")
    validate_input(arguments, tool["inputSchema"])
    if name == "research_article_topics" and bool(arguments.get("preferredAudienceId")) != ("expectedEditorialCatalogVersion" in arguments):
        raise ValidationError("Audience selection requires its current editorial catalog version.")
    principal = valid_grant(principal.grant["id"], scope=TOOL_SCOPES[name])
    company = company_for(principal.user, arguments["companyId"], principal.grant)
    if client_is_directory_app(principal.grant):
        return _private_tool(principal.user, company, name, arguments)
    if name == "get_startup_account":
        return operations.account(principal.user, company)
    if name == "get_article_capabilities":
        return operations.capabilities(principal.user, company)
    if name == "list_articles":
        return operations.list_articles(principal.user, company, limit=arguments.get("limit", 20))
    if name == "get_article_run":
        return operations.run_status(principal.user, company, arguments["runId"])
    if name == "get_article_draft":
        return operations.draft(principal.user, company, arguments["runId"])
    if name in {"research_article_topics", "generate_article"}:
        # Anthropic's directory forbids AI image generation, so an article Claude
        # starts uses stock photos only (content-factory image_source="stock").
        return operations.start(principal.user, company, arguments, research=name == "research_article_topics",
                                stock_images_only=client_is_claude(principal.grant))
    if name == "revise_article_draft":
        return operations.revise(principal.user, company, arguments)
    if name == "prepare_article_publication":
        return operations.publication(principal.user, company, arguments["runId"])
    return operations.publish(principal.user, company, arguments)


def call_tool(principal, name, arguments):
    """Expose domain refusals as structured MCP errors, retaining canonical codes."""
    try:
        return _call_tool(principal, name, arguments)
    except WebsiteAuthorityError as exc:
        raise operations.ArticleOperationError(exc.as_dict(), exc.status) from exc
    except ValueError as exc:
        raise operations.ArticleOperationError({"detail": str(exc), "code": "article_configuration_invalid"}) from exc
