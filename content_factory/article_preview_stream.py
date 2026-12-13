"""Server-rendered preview documents as static pages: streamed fragments placed, site scripts removed."""
import re

from bs4 import BeautifulSoup, Comment


# React emits an inline completion call after it streams a segment. The first
# call can follow the runtime definition in the same script. Read literal DOM
# IDs only. Leave the site's JavaScript to the normal preview sanitizer.
_COMPLETE = re.compile(
    r'(?:^|;)\s*\$(RC|RS)\(\s*"([\w.:-]+)"\s*,\s*"([\w.:-]+)"\s*\)\s*(?=;|$)'
)


def _boundary_fallback(slot):
    """Return siblings up to the matching Suspense close, or None if incomplete."""
    opening = slot.previous_sibling
    if not isinstance(opening, Comment) or opening != "$?":
        return None
    fallback = []
    depth = 0
    for sibling in slot.next_siblings:
        if isinstance(sibling, Comment):
            if sibling == "/$":
                if depth == 0:
                    return fallback
                depth -= 1
            elif sibling in {"$", "$?", "$!", "$~"}:
                depth += 1
        fallback.append(sibling)
    return None


def complete_streamed_markup(document):
    if not document.find("template", id=True):
        return
    for script in document.find_all("script", src=False):
        if script.get("type", "").lower() not in {"", "text/javascript", "application/javascript"}:
            continue
        for command, first, second in _COMPLETE.findall(script.string or ""):
            slot_id, segment_id = (first, second) if command == "RC" else (second, first)
            slot_prefix = "B:" if command == "RC" else "P:"
            if not re.fullmatch(r"[\w.-]*" + slot_prefix + r"[0-9a-fA-F]+", slot_id):
                continue
            if not re.fullmatch(r"[\w.-]*S:[0-9a-fA-F]+", segment_id):
                continue
            slot = document.find("template", id=slot_id)
            segment = document.find(id=segment_id, hidden=True)
            if slot is None or segment is None:
                continue
            if any(parent is segment for parent in slot.parents) or any(parent is slot for parent in segment.parents):
                continue
            if command == "RC":
                fallback = _boundary_fallback(slot)
                if fallback is None:
                    continue
                for node in fallback:
                    node.extract()
                slot.previous_sibling.replace_with(Comment("$"))
            for child in list(segment.contents):
                slot.insert_before(child.extract())
            slot.decompose()
            segment.decompose()


def _static_copy(document):
    complete_streamed_markup(document)
    for script in document.find_all("script"):
        inert_type = str(script.get("type") or "").strip().lower()
        if (script.get("data-content-factory-inspector") == "true" and not script.get("src")):
            continue
        if inert_type not in {"application/ld+json", "application/json"}:
            script.decompose()
    for element in document.find_all(True):
        for attribute in list(element.attrs):
            if attribute.lower().startswith("on"):
                del element.attrs[attribute]
    return str(document).encode("utf-8")


def read_only_article_document(body):
    """Keep server-rendered article markup and its inspector without hydration.

    Site routers see the capability path rather than their original route, and
    site storage is unavailable in the opaque-origin sandbox. Only SSR article
    documents use this mode; other preview documents retain their existing path.
    """
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return body
    document = BeautifulSoup(text, "html.parser")
    if document.find("article") is None:
        return body
    return _static_copy(document)


# React Router and Remix write this before their client entry on a page the server rendered.
# In SPA mode the page arrives empty and renders only in the browser.
_ROUTER_BOOT = re.compile(r"window\.__(?:reactRouter|remix)Context\s*=")
_SPA_MODE = re.compile(r'"isSpaMode"\s*:\s*true')


def read_only_routed_document(body):
    """Show a server-rendered React Router or Remix page as it arrived, without its scripts.

    Their client router reads the browser address. Behind a preview proxy that
    address is the proxy path, which is no route of the site, so the router
    asks for route data that does not exist and replaces the page with the
    site's own error screen. mlai.au's articles page did this in the phone
    app's setup review on 9 December 2026 (GET /__manifest 404 at the API
    root). Every other page keeps its scripts: a static site can depend on a
    script for its styles, and a page that renders only in the browser needs
    them to show anything.
    """
    if b"__reactRouterContext" not in body and b"__remixContext" not in body:
        return body
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return body
    document = BeautifulSoup(text, "html.parser")
    boot = next((script.string for script in document.find_all("script", src=False)
                 if script.string and _ROUTER_BOOT.search(script.string)), None)
    if boot is None or _SPA_MODE.search(boot):
        return body
    return _static_copy(document)
