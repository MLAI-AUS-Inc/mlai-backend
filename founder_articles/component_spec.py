"""Decision 2026-12-28-components. Portable contract shared by the editor and the sealed website worker.

Keep this file identical in founder_articles and site_session. No user-supplied markup, text,
URL or CSS is accepted as a recipe. The worker reconstructs every declaration from its own copy.
"""
from __future__ import annotations

import re

from . import native_design

SCHEMA = "article-components-1"
ROLES = (
    "site_header", "breadcrumbs", "topic_label", "article_header", "standfirst", "byline",
    "article_meta", "hero", "contents", "audience_note", "quick_answers", "direct_answer",
    "key_facts", "takeaways", "prose_section", "subsection", "definition", "bullet_list",
    "steps", "checklist", "timeline", "decision_guide", "comparison", "pros_cons",
    "data_table", "statistic", "worked_example", "case_study", "callout", "caution",
    "quotation", "audience_paths", "code_sample", "figure", "caption", "image_pair",
    "annotated_visual", "download", "citation", "faq", "cta", "sources",
    "disclaimer", "author_bio", "related_reading", "article_footer",
)
OPENINGS = frozenset(ROLES[10:14])
SHELL = frozenset((*ROLES[:9], "author_bio", "article_footer"))
QA_TAGS = {"heading": "h2", "question": "h3", "answer": "p"}
TAGS = {
    "audience_note": "h2 h3 p", "direct_answer": "h2 p", "key_facts": "h2 h3 p ul table", "takeaways": "h2 ul ol",
    "prose_section": "h2 p", "subsection": "h3 h4 p", "definition": "h2 h3 h4 p", "bullet_list": "ul",
    "steps": "ol", "checklist": "ul ol", "timeline": "ol ul", "decision_guide": "h2 h3 h4 p ul ol",
    "comparison": "table h2 h3 h4 p ul ol", "pros_cons": "h2 h3 h4 p ul ol", "data_table": "table",
    "statistic": "h2 h3 p", "worked_example": "blockquote h2 h3 p", "case_study": "h2 h3 h4 p",
    "callout": "blockquote p", "caution": "blockquote h2 h3 p", "quotation": "blockquote",
    "audience_paths": "h2 h3 h4 p ul ol", "code_sample": "pre", "figure": "p", "caption": "p",
    "image_pair": "p", "annotated_visual": "p", "download": "p", "faq": "h2 h3 p",
    "cta": "h2 h3 p", "sources": "h2 h3 li", "disclaimer": "h2 h3 p blockquote", "related_reading": "h2 h3 p ul",
}
MAX_NODES, MAX_BYTES = 256, 65536


def _design(binding):
    if (set(binding) not in ({"variant", "accent"}, {"variant", "accent", "native"}) or binding["variant"] not in ("rules", "rail", "band", "panels")
            or not isinstance(binding["accent"], str) or not re.fullmatch("#[a-f0-9]{6}", binding["accent"])):
        raise ValueError("Unsupported article design")
    if "native" in binding:
        native_design.validate(binding["native"])
    return binding["variant"], binding["accent"]


def kit(binding):
    """A conservative per-site decision for every role. Host ownership never instructs us to add markup."""
    variant, accent = _design(binding)
    entries = {}
    for i, name in enumerate(ROLES, 1):
        zone = "top" if i <= 9 else "opening" if i <= 14 else "body" if i < 40 else "close"
        if name in ("caption", "citation"):
            zone = "linked"
        owner = "host" if name in SHELL else "inline" if name == "citation" else "parts"
        entries[name] = {"owner": owner, "zone": zone, "recipe": "inherit" if owner != "parts" else variant,
                         "fallback": "existing_slot" if owner == "host" else "original"}
        if owner == "parts" and "native" in binding:
            entries[name]["recipe"] = native_design.example(binding["native"], name)
    result = {"schema": SCHEMA, "accent": accent, "roles": entries}
    if "native" in binding:
        result["source"] = binding["native"]["source"]
    return result


def opening(binding, role, first, last):
    """Join a question to its answer paragraphs, preserving legacy packages byte for byte."""
    from .quick_answers import style as legacy
    if "native" in binding:
        _design(binding)
        return native_design.style(binding, role, QA_TAGS[role], first=first, last=last)
    return legacy(binding["variant"], binding["accent"], role, first, last)


def style(binding, role, tag):
    """Use only longhands with stable computed values. Typography and responsive sizing belong to the site."""
    variant, accent = _design(binding)
    if tag not in TAGS.get(role, "").split():
        raise ValueError("Unexpected component element")

    if "native" in binding:
        return native_design.style(binding, role, tag)

    def rule(side, px=1):
        return f"border-{side}-width:{px}px;border-{side}-style:solid;border-{side}-color:{accent}"

    width = {"rules": 1, "rail": 3, "band": 5, "panels": 1}[variant]
    space = {"rules": 12, "rail": 16, "band": 18, "panels": 14}[variant]
    if tag in ("h2", "h3", "h4"):
        if tag == "h2":
            if variant == "rail":
                return rule("left", 4) + ";padding-left:14px"
            return rule("bottom", 3 if variant == "band" else 1) + f";padding-bottom:{space}px"
        if role in ("faq", "key_facts", "pros_cons", "audience_paths", "decision_guide"):
            return rule("left", width) + f";padding-left:{space}px;margin-bottom:8px"
        return f"margin-bottom:{space}px"
    if tag == "li":
        return "padding-left:4px;padding-bottom:8px"
    if tag in ("ol", "ul"):
        indent = f"padding-left:{space + 14}px"
        if role in ("timeline", "steps", "audience_paths", "decision_guide", "pros_cons"):
            return rule("left", width) + ";" + indent
        if role in ("checklist", "takeaways", "related_reading"):
            return rule("top") + f";padding-top:{space}px;" + indent
        return indent + ";margin-bottom:18px"
    if tag == "table":
        return rule("top", max(2, width)) + ";" + rule("bottom") + ";margin-bottom:20px"
    if tag == "pre":
        return rule("left", width) + f";padding-left:{space}px;overflow-x:auto"
    if role in ("figure", "annotated_visual", "image_pair"):
        return rule("bottom", width if role != "image_pair" else 1) + ";padding-bottom:8px;margin-bottom:8px"
    if role == "caption":
        return f"margin-top:0px;margin-bottom:{space + 8}px;padding-bottom:4px"
    if role in ("prose_section", "subsection"):
        return f"margin-bottom:{space + 6}px"
    if role == "faq":
        return f"margin-top:0px;padding-left:{space + width}px"
    if role in ("disclaimer", "related_reading"):
        return rule("top") + ";padding-top:14px"
    if role == "key_facts":
        return f"margin-top:0px;margin-bottom:16px;padding-left:{space + width}px"
    if role == "quotation":
        return rule("left", max(3, width)) + f";padding-left:{space + 6}px"
    if role in ("direct_answer", "definition", "statistic", "cta", "download"):
        return rule("left", max(2, width)) + f";padding-left:{space}px;font-weight:600"
    if role == "caution":
        return rule("left", 5) + ";padding-left:16px;padding-top:8px;padding-bottom:8px"
    if variant == "panels":
        return ";".join(rule(side) for side in ("left", "right", "top", "bottom")) + (
            ";padding-top:14px;padding-right:16px;padding-bottom:14px;padding-left:16px")
    if variant == "rules":
        return rule("top") + ";" + rule("bottom") + ";padding-top:14px;padding-bottom:14px"
    return rule("left", width) + f";padding-left:{space}px;padding-top:8px;padding-bottom:8px"


def _alt(renderer, tokens, index, options, env):
    token = tokens[index]
    token.attrs["alt"] = "".join(" " if child.type in ("softbreak", "hardbreak") else child.content for child in token.children or [])
    return renderer.renderToken(tokens, index, options, env)


def _parse(markdown):
    from markdown_it import MarkdownIt

    reader = MarkdownIt("commonmark", {"html": False}).enable("table")
    reader.add_render_rule("image", _alt)
    tokens = reader.parse(markdown)
    starts = [0, *(m.end() for m in re.finditer("\n", markdown))]
    if starts[-1] < len(markdown):
        starts.append(len(markdown))
    blocks = {}
    for i, token in enumerate(tokens):
        if not token.map or token.hidden:
            continue
        if token.level == 0 and (token.nesting == 1 or token.type == "fence"):
            pass
        elif token.level != 1 or token.type != "list_item_open":
            continue
        start, end = [starts[x] for x in token.map]
        while end > start and markdown[end-1] == "\n":
            end -= 1
        tag = "pre" if token.type == "fence" else token.tag
        blocks[start, end, tag] = (token, i)
    return reader, tokens, blocks


def spans(markdown):
    """Top-level block offsets plus individual source list items, before any asset rewrite."""
    return list(_parse(markdown)[2])


def _ordered(nodes, blocks):
    """Require disjoint spans, one real Markdown block per binding and stable part references."""
    if not isinstance(nodes, list) or not 1 <= len(nodes) <= MAX_NODES:
        raise ValueError("Invalid component count")
    end = -1
    by_range = {(a, b): tag for a, b, tag in blocks if tag != "li"}
    for node in nodes:
        if (not isinstance(node, dict) or set(node) != {"id", "role", "start", "end", "style"}
                or not re.fullmatch("[a-z][a-z0-9-]{1,39}", node["id"])):
            raise ValueError("Invalid component fields")
        start, stop = node["start"], node["end"]
        if type(start) is not int or type(stop) is not int or not end <= start < stop:
            raise ValueError("Invalid component ranges")
        end = stop
        tag = "li" if node["role"] == "sources" and (start, stop, "li") in blocks else by_range.get((start, stop))
        if not tag:
            raise ValueError("Unknown component range")
        yield node, tag, blocks[start, stop, tag]


def render(markdown, nodes, binding):
    """Rebuild both HTML bodies independently. No HTML, text or declarations are copied from the plan."""
    variant, _ = _design(binding)
    reader, tokens, blocks = _parse(markdown)
    plain = reader.renderer.render(tokens, reader.options, {})
    ordered = list(_ordered(nodes, blocks))
    roles = [node["role"] for node in nodes]
    qa = [r for r in roles if r in QA_TAGS]
    if qa and (roles[:len(qa)] != qa or not re.fullmatch("heading(?:question(?:answer){1,6}){2,4}", "".join(qa))
               or len({node["id"] for node in nodes[:len(qa)]}) != len(qa)):
        raise ValueError("Invalid opening group")
    fences = {}
    for i, (node, tag, (token, index)) in enumerate(ordered):
        role = node["role"]
        if role in QA_TAGS:
            if (tag != QA_TAGS[role] or (i and markdown[nodes[i-1]["end"]:node["start"]].strip())
                    or (not i and any(t.type == "heading_open" for t in tokens[:index]))):
                raise ValueError("Invalid opening shape")
            first = i > 0 and roles[i-1] == "question"
            last = i + 1 == len(roles) or roles[i+1] != "answer"
            css = opening(binding, role, first, last)
        else:
            css = style(binding, role, tag)
        if css != node["style"]:
            raise ValueError("Unexpected component style")
        attrs = {"data-mlai-qa": role, "data-mlai-variant": "native" if "native" in binding else variant, "style": css}
        children = native_design.children(binding, role, tag)
        if children:
            for child in tokens[index + 1:]:
                if child.level <= token.level:
                    break
                for inline in child.children or ():
                    if inline.nesting >= 0 and inline.tag in children:
                        inline.attrSet("style", children[inline.tag])
                if child.nesting == 1 and child.tag in children and (child.tag != "li" or child.level == token.level+1):
                    child.attrSet("style", children[child.tag])
        if tag == "pre":
            fences[index] = attrs
        else:
            for key, value in attrs.items():
                token.attrSet(key, value)
    if fences:
        fence = reader.renderer.rules["fence"]

        def decorated(tokens, index, options, env):
            original = fence(tokens, index, options, env)
            if index not in fences:
                return original
            # All values were reconstructed above from the closed recipe, never from authored code.
            attrs = "".join(f' {key}="{value}"' for key, value in fences[index].items())
            return original.replace("<pre>", "<pre" + attrs + ">", 1)

        reader.renderer.rules["fence"] = decorated
    return plain, reader.renderer.render(tokens, reader.options, {})


def sample_nodes(markdown, binding, existing):
    """Extend a practice opening with actual sample elements for the reversible setup trial."""
    nodes = list(existing)
    boundary = nodes[-1]["end"] if nodes else 0
    examples = {"h2": "prose_section", "h3": "subsection", "h4": "subsection", "p": "prose_section",
                "blockquote": "callout", "table": "data_table", "ol": "steps", "ul": "bullet_list", "pre": "code_sample"}
    for start, end, tag in spans(markdown):
        if start < boundary or tag not in examples:
            continue
        role = examples[tag]
        if tag == "p" and markdown[start:end].startswith("!["):
            role = "figure"
        nodes.append({"id": f"trial-{len(nodes)}", "role": role, "start": start, "end": end,
                      "style": style(binding, role, tag)})
        boundary = end
    return nodes
