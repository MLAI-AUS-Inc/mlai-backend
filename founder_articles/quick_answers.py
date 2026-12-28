"""A small, pinned binding between the writer's part IDs and one proved website method.

Only the first save can opt in. The hint never contains CSS or content, and the website's
design inputs are measured, proved tokens. All text still belongs to document.py.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
from html.parser import HTMLParser
import json
import re
from typing import Mapping

from . import component_spec, inline

KEY = "_quick_answers"
CAPABILITY = "quick-answers-1"
VARIANTS = ("rail", "rules", "panels", "band")


def digest(value) -> str:
    """Stable across the handover, an edit followed by undo, and a process restart."""
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def style(variant: str, accent: str, role: str, first: bool, last: bool) -> str:
    """Only longhand declarations on the actual reading elements. Inherit the site's type and colours."""
    if variant not in VARIANTS or not re.fullmatch(r"#[0-9a-f]{6}", accent):
        raise ValueError("Unknown Quick Answers design")

    def border(side, width):
        return f"border-{side}-width:{width}px;border-{side}-style:solid;border-{side}-color:{accent}"

    if role == "heading":
        return border("bottom", 3 if variant == "band" else 1) + ";padding-bottom:12px;margin-bottom:16px"
    question = role == "question"
    rules = []
    if variant == "rules":
        if question:
            rules.append("margin-top:20px")
        if last:
            rules.extend([border("bottom", 1), "padding-bottom:16px"])
    elif variant == "panels":
        rules.extend([border("left", 1), border("right", 1), "padding-left:16px", "padding-right:16px"])
        if question:
            rules.extend([border("top", 1), "padding-top:16px", "margin-top:16px"])
        if last:
            rules.extend([border("bottom", 1), "padding-bottom:16px"])
    elif variant == "rail":
        rules.extend([border("left", 4), "padding-left:18px"])
        if question:
            rules.append("margin-top:18px")
    elif question:
        rules.extend([border("left", 6), "padding-left:12px", "margin-top:24px"])
    else:
        rules.append("padding-left:18px")
    if not question:
        rules.extend(["margin-top:0px", "padding-top:8px" if first else "padding-top:12px"])
    rules.append("margin-bottom:16px" if last else "margin-bottom:0px")
    return ";".join(rules)


def _members(document: Mapping, hint: Mapping):
    """Resolve explicit references only. Reject a partial, interleaved or ambiguous opening."""
    if (not isinstance(hint, dict) or set(hint) != {"schema", "opening", "groups"} or hint["schema"] != "article-roles-1"
            or hint["opening"] != "quick_answers" or not isinstance(hint["groups"], list) or len(hint["groups"]) != 1):
        return []
    group = hint["groups"][0]
    if (not isinstance(group, dict) or set(group) != {"id", "role", "heading", "items", "reason"}
            or group["id"] != "opening-1" or group["role"] != hint["opening"] or group["reason"] != "distinct_reader_questions"
            or not isinstance(group["items"], list) or not 2 <= len(group["items"]) <= 4):
        return []
    refs = [(group["heading"], "heading", False, False)]
    for item in group["items"]:
        if not isinstance(item, dict) or set(item) != {"question", "answer"}:
            return []
        answers = item["answer"]
        if not isinstance(answers, list) or not 1 <= len(answers) <= 6:
            return []
        refs.append((item["question"], "question", False, False))
        refs.extend((key, "answer", index == 0, index == len(answers) - 1) for index, key in enumerate(answers))
    parts = document["parts"]
    start = next((i for i, part in enumerate(parts) if part["id"] == group["heading"]), None)
    if start is None or start + len(refs) > len(parts) or any(p["kind"] == "heading" for p in parts[:start]):
        return []
    following = parts[start + len(refs):]
    if following and following[0]["kind"] == "heading" and following[0].get("level") != 2:
        return []
    seen = set()
    for part, (key, role, _, _) in zip(parts[start:], refs):
        if part["id"] != key or (part["kind"], part.get("level")) != {
                "heading": ("heading", 2), "question": ("heading", 3), "answer": ("text", None)}[role]:
            return []
        words = inline.words(part["text"]).strip().casefold()
        if not words:
            return []
        if role == "question":
            if len(words) < 2 or not words.endswith("?") or words in seen:
                return []
            seen.add(words)
    return refs


class _Handles(HTMLParser):
    """Capture may put a part handle on an outer wrapper. Only style the real reading element."""

    def __init__(self):
        super().__init__()
        self.tags = []

    def handle_starttag(self, tag, attrs):
        if "data-part" in dict(attrs):
            self.tags.append(tag)


def _can_review(design) -> bool:
    from .look import filled

    for name in ("h2", "h3", "p"):
        probe = _Handles()
        probe.feed(filled(design.blocks[name], {"PART": ' data-part="probe"', "AT": ' data-at="text"', "WORDS": "Text"}))
        probe.close()
        if probe.tags != [name]:
            return False
    return True


def pin(document, hint, connection, setup, organization_id):
    """One decision saved atomically with the new document. An absent pin always means legacy."""
    from website_adapter.presentation import method_digest, scope_digest, supported, supports_components
    from . import components, look

    full = isinstance(hint, dict) and hint.get("schema") == components.HINT

    if (not connection or not setup or connection.state != "connected" or connection.organization_id != organization_id
            or setup.connection_id != connection.pk or not supported(setup.method) or not setup.prepared_commit
            or not (supports_components(setup.method) and components.valid(document, hint) if full else _members(document, hint))):
        return document
    design = look.read(setup.look)
    if not design.of_website or (not full and not _can_review(design)):
        return document
    recipe = setup.method["quick_answers"]
    binding = {"hint": deepcopy(hint), "variant": recipe["variant"], "accent": recipe["accent"].lower(),
               "method_digest": method_digest(setup.method), "scope_digest": scope_digest(connection, setup),
               "look": design.name, "schema": CAPABILITY}
    if full:
        if "native" in recipe:
            binding["native"] = deepcopy(recipe["native"])
        return components.bind(document, binding, design)
    candidate = {**document, KEY: binding}
    return candidate if resolve(candidate) else document


def resolve(document):
    """Return one ordered plan for editor and site. Map Markdown source ranges before URL rewriting."""
    if document.get(KEY, {}).get("schema") == component_spec.SCHEMA:
        from . import components
        return components.resolve(document)
    return [node for node, _ in _resolved_tokens(document)]


def _resolved_tokens(document, *, tokens=None):
    if KEY not in document:
        return []
    from .package import _markdown, written_parts

    binding = document[KEY]
    refs = _members(document, binding["hint"])
    if not refs:
        return []
    markdown, spans = written_parts(document)
    if tokens is None:
        tokens = _markdown().parse(markdown)
    starts = [0, *(match.end() for match in re.finditer("\n", markdown))]
    openings = {(starts[t.map[0]], starts[t.map[1]] - 1): t for t in tokens
                if t.level == 0 and t.map and t.nesting == 1}
    nodes = []
    for key, role, first, last in refs:
        if key not in spans:
            return []
        start, end = spans[key]
        token = openings.get((start, end))
        if not token or token.tag != {"heading": "h2", "question": "h3", "answer": "p"}[role]:
            return []
        css = style(binding["variant"], binding["accent"], role, first, last)
        nodes.append(({"id": key, "role": role, "start": start, "end": end, "style": css}, token))
    return nodes


def present(document, content, legacy_version):
    """Attach the tested styles directly to verified top-level Markdown tokens, with no copy of the words."""
    from .package import _markdown

    if KEY not in document:
        return {}
    if document[KEY]["schema"] == component_spec.SCHEMA:
        from . import components
        return components.present(document, content, legacy_version)
    reader, env = _markdown(), {}
    tokens = reader.parse(content["body_markdown"], env)
    resolved = _resolved_tokens(document, tokens=tokens)
    if not resolved:
        return {}
    binding = document[KEY]
    plan = {name: binding[name] for name in ("schema", "method_digest", "scope_digest", "variant")}
    order = [(part["id"], part["kind"]) for part in document["parts"]]
    plan.update(revision=digest([binding, order]), content_digest=legacy_version, nodes=[node for node, _ in resolved])
    for node, token in resolved:
        token.attrSet("data-mlai-qa", node["role"])
        token.attrSet("data-mlai-variant", binding["variant"])
        token.attrSet("style", node["style"])
    return {"version": digest(plan), "presentation": plan, "body_html": reader.renderer.render(tokens, reader.options, env)}


def layout(document, nodes):
    """Unlike delivery version, this identity stays the same while a founder corrects a word."""
    if document[KEY]["schema"] == component_spec.SCHEMA:
        return digest([document[KEY], [(n["id"], n["role"], n["tag"], n["occurrence"]) for n in nodes]])
    return digest([document[KEY], [(node["id"], node["role"]) for node in nodes]])


def components_eligible(organization_id=None):
    """Enrol independently of the earlier Quick Answers pilot."""
    from django.conf import settings

    allowed = getattr(settings, "ARTICLES_COMPONENTS_ORGANIZATIONS", ())
    if allowed == frozenset({"automatic"}):
        # Only real Organization.pk values can receive a trial. A missing or
        # malformed connection must not be treated as an organisation.
        from scripts.validate_articles_deploy_config import article_organization_ids

        key = str(organization_id)
        return key in article_organization_ids(key)
    return str(organization_id) in allowed if organization_id is not None else bool(allowed)


def eligible(organization_id=None):
    """Only explicitly enrolled startups can receive new bindings. Existing pins live independently."""
    from django.conf import settings

    allowed = getattr(settings, "ARTICLES_QUICK_ANSWERS_ORGANIZATIONS", ())
    return str(organization_id) in allowed if organization_id is not None else bool(allowed)


def for_draft(document, hint, organization):
    """Optional design resolution cannot roll back an otherwise valid paid article."""
    from .components import HINT

    full = isinstance(hint, dict) and hint.get("schema") == HINT
    if not hint or not (components_eligible(organization.pk) if full else eligible(organization.pk) or components_eligible(organization.pk)):
        return document
    import logging
    from django.db import transaction

    try:
        from website_adapter.models import WebsiteSetup
        from .website import connection_of

        with transaction.atomic():
            connection = connection_of(organization)
            if connection and connection.organization_id == organization.pk:
                setup = WebsiteSetup.objects.filter(connection=connection).first()
                return pin(document, hint, connection, setup, organization.pk)
    except Exception:
        logging.getLogger(__name__).exception("Article design unavailable. Keeping the portable article.")
    return document


def compatible(document, look):
    """Only the very same website look can stand in for the approved design."""
    return KEY not in document or bool(look.of_website and look.name == document[KEY]["look"])


def editor_state(document, look):
    """A single set of roles for all redraws, including a dissolved group with no members."""
    if KEY not in document:
        return {}
    nodes = resolve(document)
    fields = ("id", "role", "style", "tag", "occurrence", "children") if document[KEY]["schema"] == component_spec.SCHEMA else ("id", "role", "style")
    return {"layout": layout(document, nodes), "variant": "native" if "native" in document[KEY] else document[KEY]["variant"],
            "treatment": [{k: n[k] for k in fields if k in n} for n in nodes] if compatible(document, look) else []}


def collection(organization):
    """Ask for a changed outline only on a fully proved site. A failed trial may still support v1."""
    if not components_eligible(organization.pk):
        return CAPABILITY if eligible(organization.pk) else None
    import logging
    from django.db import transaction

    try:
        from website_adapter.models import WebsiteSetup
        from website_adapter.presentation import supported, supports_components
        from .website import connection_of

        with transaction.atomic():
            connection = connection_of(organization)
            if not connection or connection.state != "connected" or connection.organization_id != organization.pk:
                return None
            setup = WebsiteSetup.objects.filter(connection=connection).only("method", "prepared_commit").first()
            if setup and setup.prepared_commit and setup.connection_id == connection.pk:
                if supports_components(setup.method):
                    return component_spec.SCHEMA
                if supported(setup.method):
                    return CAPABILITY
    except Exception:
        logging.getLogger(__name__).exception("Article design unavailable. Asking for the ordinary article.")
    return None
