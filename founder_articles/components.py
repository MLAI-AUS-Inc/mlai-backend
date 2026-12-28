"""Bind explicit writer roles to existing editable parts on a proved site. No generated reader copy."""
from __future__ import annotations

from html.parser import HTMLParser
import json
from itertools import chain

from . import component_spec as spec, inline, quick_answers as qa

HINT = "article-roles-2"
EVIDENCED = frozenset({"quotation", "statistic", "case_study"})
ONCE = spec.OPENINGS | {"audience_note", "worked_example", "cta", "sources", "faq", "related_reading", "disclaimer"}


def valid(document, hint):
    """Only a complete, unique, ordered partition from the writer may select a composition."""
    if (not isinstance(hint, dict) or set(hint) != {"schema", "opening", "groups"} or hint["schema"] != HINT
            or not isinstance(hint["groups"], list) or not 1 <= len(hint["groups"]) <= len(document["parts"])):
        return False
    seen, ids, opening = set(), [], "none"
    for group in hint["groups"]:
        if not isinstance(group, dict) or set(group) != {"role", "parts"}:
            return False
        name, parts = group["role"], group["parts"]
        if (not isinstance(name, str) or not isinstance(parts, list) or not parts
                or name not in spec.ROLES or name in spec.SHELL or name in ("caption", "citation")
                or (name in ONCE and name in seen)):
            return False
        if name in spec.OPENINGS:
            if seen - {"audience_note"}:
                return False
            opening = name
        if name == "audience_note" and seen:
            return False
        ids.extend(parts)
        seen.add(name)
    return (opening == hint["opening"] and ids == [p["id"] for p in document["parts"]]
            and len(json.dumps(hint, ensure_ascii=False).encode()) <= 32768)


def _qa_roles(parts):
    """The opening is atomic. A split or missing answer never borrows the next paragraph."""
    if not parts or _kind(parts[0]) != "h2":
        return []
    roles, questions, answers = ["heading"], set(), 0
    for part in parts[1:]:
        tag = _kind(part)
        if tag == "h3":
            question = inline.words(part["text"]).strip().casefold()
            if (questions and not answers) or len(question) < 2 or not question.endswith("?") or question in questions:
                return []
            roles.append("question")
            questions.add(question)
            answers = 0
        elif tag == "text" and questions and answers < 6 and inline.words(part["text"]).strip():
            roles.append("answer")
            answers += 1
        else:
            return []
    return roles if 2 <= len(questions) <= 4 and answers else []


def _kind(part):
    return "h" + str(part["level"]) if part["kind"] == "heading" else part["kind"]


def _shape(role, parts):
    """Prefer leaving a changed group in ordinary prose to silently relabelling it."""
    kinds = [_kind(p) for p in parts]
    if role == "quick_answers":
        return _qa_roles(parts)
    if role in ("figure", "annotated_visual", "image_pair"):
        if kinds != ["picture"] * (2 if role == "image_pair" else 1):
            return []
        if role == "image_pair" and parts[0]["picture"] == parts[1]["picture"]:
            return []
    elif role == "code_sample":
        if kinds != ["code"]:
            return []
    elif role == "sources":
        if "source" not in kinds or any(k != "source" for k in kinds[int(kinds[0] in ("h2", "h3")):]):
            return []
    elif role == "faq":
        questions = parts[int(kinds[0] == "h2"):]
        if not questions or any(p["kind"] != "question" or not p["question"].strip() or not p["items"]
                                or any(not inline.words(item).strip() for item in p["items"]) for p in questions):
            return []
    elif role in ("cta", "download"):
        if kinds[-1] != ("button" if role == "cta" else "file") or any(k not in ("h2", "h3", "text") for k in kinds[:-1]):
            return []
    elif role == "takeaways":
        if not any(p["kind"] == "list" and len(p["items"]) >= 2 for p in parts):
            return []
    elif role == "key_facts":
        if kinds.count("h3") < 2 and not any(p["kind"] == "list" and len(p["items"]) >= 2 for p in parts):
            return []
    elif role == "direct_answer":
        if kinds not in (["text"], ["h2", "text"]):
            return []
    elif any(k in ("picture", "code", "question", "source", "file", "button") for k in kinds):
        return []
    return [role] * len(parts)


def _tags(part, document):
    """Match a part to the Markdown tags it already emits, including compound editor handles."""
    kind = _kind(part)
    if kind == "picture":
        picture = document["pictures"][part["picture"]]
        if not picture["url"]:
            return []
        return ["p", "p"] if picture["caption"] else ["p"]
    if kind == "question":
        return ["h3", *(["p"] * len(part["items"]))]
    if kind == "list":
        return ["ol" if part["ordered"] else "ul"]
    return [{"source": "li", "quote": "blockquote", "code": "pre", "text": "p", "file": "p", "button": "p"}.get(kind, kind)]


class _Native(HTMLParser):
    """Recognise unambiguous reading targets inside a single editable part."""

    def __init__(self, template):
        from .look import filled

        super().__init__()
        self.shape = []
        self.feed(filled(template, {"PART": ' data-part="probe"', "AT": ' data-at="caption"',
                                   "SRC": "image", "ALT": "alt", "WORDS": "words", "HEAD": "head", "ROWS": "rows"}))
        self.close()

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if "data-part" in fields:
            tag += ":part" if fields["data-part"] == "probe" else ":other"
        if "data-at" in fields:
            tag += ":at" if fields["data-at"] == "caption" else ":other"
        if tag == "img" and (fields.get("src"), fields.get("alt")) != ("image", "alt"):
            tag = "other"
        self.shape.append(tag)

    def handle_endtag(self, tag):
        if tag != "img":
            self.shape.append("/" + tag)

    def handle_data(self, data):
        if data.strip():
            self.shape.append("#" + data.strip())


def _handles(design):
    """Keep the edit handle on its owner, and style just the verified reading elements."""
    from .look import filled

    usable = []
    for block, tag in (("p", "p"), ("h2", "h2"), ("h3", "h3"), ("h4", "h4"), ("ul", "ul"), ("ol", "ol"),
                       ("li", "li"), ("code", "pre"), ("quote", "blockquote"), ("table", "table"),
                       ("picture", "p"), ("caption", "p")):
        probe = qa._Handles()
        probe.feed(filled(design.blocks[block], {"PART": ' data-part="probe"', "AT": ' data-at="text"', "WORDS": "Text"}))
        probe.close()
        if probe.tags == [tag]:
            usable.append(block)
    if _Native(design.blocks["table"]).shape == [
            "div:part", "table", "thead", "#head", "/thead", "tbody", "#rows", "/tbody", "/table", "/div"]:
        usable.append("table")
    if _Native(design.blocks["picture"]).shape == ["figure:part", "img", "/figure"]:
        usable.append("figure")
    if "picture-captioned" in design.blocks:
        usable = [key for key in usable if key != "caption"]
        if _Native(design.blocks["picture-captioned"]).shape == [
                "figure:part", "img", "figcaption:at", "#words", "/figcaption", "/figure"]:
            usable.append("picture-captioned")
    return usable


def bind(document, binding, design):
    """Store identities and proven editable handles with the draft, leaving all its text in the document."""
    binding = {**binding, "schema": spec.SCHEMA, "handles": _handles(design)}
    # Reuse the writer's evidence only while both the qualified words and their sources still match.
    parts = {p["id"]: p for p in document["parts"]}
    evidence = {g["parts"][0]: qa.digest([parts[key] for key in g["parts"]])
                for g in binding["hint"]["groups"] if g["role"] in EVIDENCED}
    if evidence:
        binding.update(evidence=evidence, sources=_source_digest(document))
    candidate = {**document, qa.KEY: binding}
    return candidate if resolve(candidate) else document


def _source_digest(document):
    sources = [p for p in document["parts"] if p["kind"] == "source"]
    return qa.digest(sources) if any(p["link"] for p in sources) else None


def _nodes(document, parts, role, segments, handles, design):
    roles = _shape(role, parts)
    if not roles:
        return []
    if role in ("image_pair", "annotated_visual"):
        pictures = [document["pictures"][p["picture"]] for p in parts]
        if any(not picture["alt"].strip() for picture in pictures) or len({p["url"] for p in pictures}) != len(parts):
            return []
    result = []
    for index, (part, name) in enumerate(zip(parts, roles)):
        # Keep the offer together for review, but apply the site's button treatment
        # only to its action. Descriptive paragraphs must not look clickable.
        if "native" in design and name in ("cta", "download") and part["kind"] == "text":
            name = "prose_section"
        key = part["id"]
        tags = _tags(part, document)
        if not tags or [row[2] for row in segments.get(key, ())] != tags:
            return []
        for occurrence, (start, end, tag) in enumerate(segments[key]):
            block = {"blockquote": "quote", "pre": "code"}.get(tag, tag)
            editor_tag = tag
            if part["kind"] == "picture":
                block = "caption" if occurrence else "picture"
                if len(tags) == 2 and "picture-captioned" in handles:
                    block = "picture-captioned"
                    editor_tag = "figcaption" if occurrence else "figure"
                elif not occurrence and "figure" in handles:
                    block = editor_tag = "figure"
                if occurrence:
                    name = "caption"
            if block not in handles:
                return []
            if name in spec.QA_TAGS:
                first = index > 0 and roles[index-1] == "question"
                last = index + 1 == len(roles) or roles[index+1] != "answer"
                css = spec.opening(design, name, first, last)
            else:
                if tag not in spec.TAGS[name].split():
                    return []
                css = spec.style(design, name, tag)
            result.append({"id": key, "role": name, "start": start, "end": end, "style": css, "tag": editor_tag, "occurrence": occurrence})
            children = spec.native_design.children(design, name, tag)
            if children:
                result[-1]["children"] = children
    return result


def _design(binding):
    return {k: binding[k] for k in ("accent", "variant", "native") if k in binding}


def resolve(document):
    """Resolve contiguous groups independently after edits. Only the writer can introduce a new role."""
    from .package import written_parts

    binding = document[qa.KEY]
    design = _design(binding)
    markdown, ranges = written_parts(document)
    parts = document["parts"]
    positions = {p["id"]: i for i, p in enumerate(parts)}
    blocks = spec.spans(markdown)
    segments = {}
    # Source entries share their list. Every other part owns one or more whole roots.
    index = 0
    for key, (a, b) in ranges.items():
        while index < len(blocks) and blocks[index][0] < a:
            index += 1
        entries = []
        source = parts[positions[key]]["kind"] == "source"
        while index < len(blocks) and blocks[index][0] < b:
            start, end, tag = blocks[index]
            if end <= b and (tag == "li") == source:
                entries.append((start, end, tag))
            index += 1
        if entries and entries[0][0] == a and entries[-1][1] == b:
            segments[key] = entries
    matched = []
    sources = _source_digest(document) if binding.get("evidence") else None
    for group in binding["hint"]["groups"]:
        keys, role = group["parts"], group["role"]
        start = positions.get(keys[0])
        if start is None:
            continue
        candidates = parts[start:start + len(keys)]
        if keys != [p["id"] for p in candidates]:
            continue
        if role in EVIDENCED and (not sources or sources != binding.get("sources")
                                  or binding.get("evidence", {}).get(keys[0]) != qa.digest(candidates)):
            continue
        if role in spec.OPENINGS and any(p["kind"] == "heading" for p in parts[:start]):
            continue
        if role == "quick_answers" and start and any(p["id"] in segments for p in parts[:start]):
            continue
        nodes = _nodes(document, candidates, role, segments, binding["handles"], design)
        if nodes:
            matched.append((start, nodes))
    nodes = list(chain.from_iterable(group for _, group in sorted(matched)))
    if len(nodes) > spec.MAX_NODES or len(json.dumps(nodes).encode()) > spec.MAX_BYTES - 1024:
        return []
    return nodes


def present(document, content, version):
    nodes = resolve(document)
    if not nodes:
        return {}
    binding = document[qa.KEY]
    plan = {k: binding[k] for k in ("schema", "method_digest", "scope_digest", "variant")}
    plan.update(revision=qa.digest([binding, [(p["id"], p["kind"]) for p in document["parts"]]]),
                content_digest=version, nodes=[{k: n[k] for k in ("id", "role", "start", "end", "style")} for n in nodes])
    plain, html = spec.render(content["body_markdown"], plan["nodes"], _design(binding))
    if plain != content["body_html"]:
        raise ValueError("Component markup differs from the canonical article")
    return {"version": qa.digest(plan), "presentation": plan, "body_html": html}
