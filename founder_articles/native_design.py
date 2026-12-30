"""Portable, data-only design contract. Keep identical in founder_articles and site_session.

The worker extracts site examples. Both consumers generate styles from the same bounded
measurements, never from CSS or markup embedded in an article or in a saved program.
"""
from __future__ import annotations

import re

NATIVE = "article-native-1"
DESIGN_VERSION = 2
CODE_FAMILY = "code"
FAMILIES = {
    "card": ("key_facts", "statistic", "case_study", "worked_example", "audience_paths", "pros_cons", "decision_guide"),
    "answer": ("quick_answers", "faq", "direct_answer", "definition"),
    "note": ("audience_note", "callout", "caution", "disclaimer"),
    "quote": ("quotation",),
    "list": ("bullet_list", "checklist", "steps", "timeline", "takeaways", "related_reading", "sources"),
    "table": ("comparison", "data_table"),
    "cta": ("cta", "download"),
    "image": ("caption", "image_pair", "figure", "annotated_visual"),
    CODE_FAMILY: ("code_sample",),
    "text": ("prose_section", "subsection"),
}
FAMILY = {role: key for key, roles in FAMILIES.items() for role in roles}
FAMILY.update(heading="answer", question="answer", answer="answer")
COLOUR = re.compile(r"#[0-9a-f]{6}")
_LIMITS = {"x": 32, "y": 32, "radius": 36, "line": 6, "gap": 40}


def validate(native):
    """Require fully normalised tokens. No path, selector, URL, unit or text crosses this boundary."""
    if (not isinstance(native, dict) or set(native) != {"version", "source", "paper", "ink", "pieces"}
            or type(native["version"]) is not int or native["version"] not in (1, DESIGN_VERSION)
            or not isinstance(native["source"], str) or not re.fullmatch("[0-9a-f]{64}", native["source"])
            or any(not isinstance(native[k], str) or not COLOUR.fullmatch(native[k]) for k in ("paper", "ink"))
            or not isinstance(native["pieces"], dict) or not native["pieces"].keys() - {"cta", "text"} or native["pieces"].keys() - FAMILIES.keys()):
        raise ValueError("Unsupported website design")
    for part in native["pieces"].values():
        if not isinstance(part, dict) or not part:
            raise ValueError("Missing design evidence")
        for prop, value in part.items():
            if prop in _LIMITS:
                ok = type(value) is int and 0 <= value <= _LIMITS[prop]
            elif prop in ("fg", "bg", "edge"):
                ok = isinstance(value, str) and COLOUR.fullmatch(value)
            elif prop == "side":
                ok = value in ("top", "left", "bottom", "all")
            elif prop == "weight":
                ok = type(value) is int and value in (400, 500, 600, 700, 800, 900)
            elif prop == "stroke":
                ok = value in ("solid", "dashed", "dotted", "double")
            else:
                ok = False
            if not ok:
                raise ValueError("Invalid design token")


def _lum(colour):
    channels = [int(colour[i:i + 2], 16)/255 for i in (1, 3, 5)]
    return sum(w * (x/12.92 if x <= .04045 else ((x + .055)/1.055)**2.4)
               for x, w in zip(channels, (.2126, .7152, .0722)))


def contrast(a, b):
    lo, hi = sorted((_lum(a), _lum(b)))
    return (hi + .05)/(lo + .05)


def _blend(fg, bg, fraction):
    return "#" + "".join(f"{round(int(fg[i:i+2],16)*fraction + int(bg[i:i+2],16)*(1-fraction)):02x}"
                          for i in (1, 3, 5))


def example(native, role):
    """Select a sibling example only when this website lacks a direct analogue."""
    family, pieces = FAMILY[role], native["pieces"]
    for key in (family, *{"answer": ("note", "quote"), "note": ("quote",), "quote": ("note",),
                         "table": ("list",), "image": ("text",)}.get(family, ()), "card", "note", "text"):
        if key in pieces:
            return key
    return next(k for k in ("quote", "answer", "list", "table", "image", CODE_FAMILY) if k in pieces)


def _tokens(binding, role):
    native = binding["native"]
    part = native["pieces"][example(native, role)]
    paper, ink = native["paper"], native["ink"]
    edge = part.get("edge", binding["accent"])
    bg = part.get("bg", paper)
    fg = part.get("fg", ink)
    if contrast(fg, bg) < 4.5:
        fg = max((ink, "#111111", "#ffffff", "#000000"), key=lambda c: contrast(c, bg))
    return part, paper, edge, bg, fg


def style(binding, role, tag, *, first=True, last=True):
    """Translate the site's native element geometry into responsive reading blocks."""
    part, paper, edge, bg, fg = _tokens(binding, role)
    x, y = max(8, part.get("x", 16)), max(6, part.get("y", 12))
    gap = max(10, part.get("gap", y + 6))
    radius, line = part.get("radius", 0), part.get("line", 0)
    family = FAMILY[role]
    css = {}

    def border(side):
        css.update({f"border-{side}-width": f"{max(1, line)}px", f"border-{side}-style": part.get("stroke", "solid"),
                    f"border-{side}-color": edge})

    def panel(start=True, end=True):
        # Vertical joins keep each question and all its paragraphs one continuous card.
        side = part.get("side", "all" if line else "")
        if bg == paper and not side:
            side = "bottom" if not radius else ""
        if bg == paper and radius and not line:
            fill = _blend(edge, paper, .07)
        else:
            fill = bg
        css.update({"background-color": fill, "color": fg if contrast(fg, fill) >= 4.5 else
                    max(("#000000", "#ffffff"), key=lambda c: contrast(c, fill)),
                    "padding-left": f"{x}px", "padding-right": f"{x}px",
                    "padding-top": f"{y if start else 4}px", "padding-bottom": f"{y if end else 4}px",
                    "margin-top": f"{gap if start else 0}px", "margin-bottom": f"{gap if end else 0}px"})
        for place in ("left", "right", "top", "bottom"):
            if side in (place, "all") and not (place == "top" and not start or place == "bottom" and not end):
                border(place)
        if radius:
            for place, show in (("top", start), ("bottom", end)):
                for corner in ("left", "right"):
                    css[f"border-{place}-{corner}-radius"] = f"{radius if show else 0}px"

    if role in ("question", "answer"):
        panel(role == "question", role == "answer" and last)
        if role == "answer" and not first:
            css["padding-top"] = f"{max(6,y//2)}px"
    elif tag in ("h2", "h3", "h4"):
        css.update({"margin-top": f"{gap + y}px", "margin-bottom": f"{max(6, y//2)}px"})
        if line and tag == "h2" and part.get("side") in ("top", "bottom"):
            border(part["side"])
            css["padding-" + part["side"]] = f"{y}px"
    elif tag in ("ul", "ol"):
        if role in ("takeaways", "checklist", "timeline", "key_facts", "audience_paths"):
            panel()
        css.update({"padding-left": f"{x + 24}px", "list-style-type": "decimal" if tag == "ol" else "disc",
                    "margin-bottom": f"{gap}px"})
    elif tag == "li":
        css.update({"padding-left": f"{x//3}px", "padding-bottom": f"{y}px"})
    elif tag == "table":
        # Decision 2026-12-28-native-tables. V1 proofs include the exact CSS on the table and its cells.
        css.update({"margin-bottom": f"{gap}px", "overflow-wrap": _wrap(binding), "border-collapse": "collapse"})
        if binding["native"]["version"] == 2:
            # Let the browser fit whole words first. Only the table can scroll when they cannot fit.
            css.update({"display": "block", "max-width": "100%", "overflow-x": "auto"})
        border("bottom")
    elif tag == "pre":
        panel()
        css["overflow-x"] = "auto"
    elif family == "image":
        css.update({"margin-top": f"{0 if role == 'caption' else gap}px",
                    "margin-bottom": f"{gap if role == 'caption' else y//2}px"})
        if role == "caption":
            css["padding-left"] = f"{x//2}px"
        elif radius:
            for corner in ("top-left", "top-right", "bottom-left", "bottom-right"):
                css[f"border-{corner}-radius"] = f"{radius}px"
        elif line:
            border("bottom")
    elif family == "text" or role in ("sources", "related_reading", "pros_cons", "comparison", "decision_guide"):
        css["margin-bottom"] = f"{gap}px"
    else:
        panel()
    return ";".join(f"{k}:{v}" for k, v in css.items())


def _wrap(binding):
    return "anywhere" if binding["native"]["version"] == 1 else "normal"


def children(binding, role, tag):
    """The same longhands go onto the actual cells and markers in both editor and article."""
    if "native" not in binding:
        return {}
    links = {}
    if role in ("sources", "related_reading") and tag in ("li", "ul", "p"):
        paper = binding["native"]["paper"]
        colors = (binding["accent"], binding["native"]["ink"], "#000000", "#ffffff")
        ink = next(color for color in colors if contrast(color, paper) >= 4.5)
        links["a"] = f"color:{ink};text-decoration-line:underline"
        if tag != "ul":
            return links
    if tag not in ("ol", "ul", "table", "pre"):
        # Scoped descendant colours keep the site's paragraph, strong and link
        # selectors from painting dark text on a dark callout (or vice versa).
        rules = dict(item.split(":") for item in style(binding, role, tag).split(";"))
        if tag == "p" and FAMILY[role] == "image" and role != "caption":
            corners = ";".join(f"{p}:{v}" for p, v in rules.items() if p.endswith("-radius"))
            return {"img": corners} if corners else {}
        if "background-color" not in rules:
            return {}
        ink = f"color:{rules['color']};background-color:{rules['background-color']}"
        nested = {key: ink for key in ("strong", "em", "code")}
        if tag == "blockquote":
            nested["p"] = ink
        nested["a"] = ink + ";text-decoration-line:underline"
        return nested
    if tag == "pre":
        return {}
    part, paper, edge, bg, fg = _tokens(binding, role)
    if tag != "table":
        marker = "decimal" if tag == "ol" else "disc"
        space = min(16, max(4, part.get("y", 12)//2))
        item = f"display:list-item;list-style-type:{marker};padding-bottom:{space}px"
        rules = dict(pair.split(":") for pair in style(binding, role, tag).split(";"))
        if "color" in rules:
            item += ";color:" + rules["color"]
        return {"li": item, **links}
    x, y = min(14, max(7, part.get("x", 16)//2)), min(14, max(6, part.get("y", 12)//2))
    cell = (f"padding-left:{x}px;padding-right:{x}px;padding-top:{y}px;padding-bottom:{y}px;"
            f"border-bottom-width:1px;border-bottom-style:solid;border-bottom-color:{edge};overflow-wrap:{_wrap(binding)}")
    if binding["native"]["version"] == 2:
        cell += ";word-break:normal;white-space:normal"
    return {"td": cell, "th": f"{cell};background-color:{bg};color:{fg};font-weight:{max(600,part.get('weight', 600))}"}
