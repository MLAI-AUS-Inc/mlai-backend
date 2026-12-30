"""How a founder's website looks, kept so an article can be shown in it at once.

When a website is connected, a finished test article is built on it and its page
is saved. The words of the test article are swapped for markers, and one example
of every kind of block is kept beside it. Filling the markers shows any article
as that website would, with nothing of the website running. It is a picture: the
real page is built and checked when the founder is happy with the article.
"""
from __future__ import annotations

import gzip
import hashlib
from html import escape
from html.parser import HTMLParser
import io
import json
import logging
import re
from typing import Dict, Mapping, NamedTuple, Optional

logger = logging.getLogger(__name__)
LARGEST, LARGEST_OPEN = 8_000_000, 40_000_000
MARKER = re.compile(r"%%MLAI:([A-Z0-9-]+)%%")
# The markers an example needs before it may stand in for the plain tag.
NEEDED = {**{name: ("PART", "AT", "WORDS") for name in ("p", "h2", "h3", "h4", "code")},
          **{name: ("PART", "INNER") for name in ("ul", "ol", "quote")}, **{name: ("AT", "WORDS") for name in ("li", "quote-p", "th", "td")},
          "table": ("PART", "HEAD", "ROWS"), "tr": ("INNER",), "picture": ("PART", "SRC", "ALT"), "caption": ("PART", "AT", "WORDS"),
          "picture-captioned": ("PART", "SRC", "ALT", "AT", "WORDS"),  # For a website that keeps the two together.
          "strong": ("WORDS",), "em": ("WORDS",), "a": ("HREF", "WORDS"), "mono": ("WORDS",)}
PLAIN_BLOCKS: Dict[str, str] = {
    **{name: f"<{name}%%MLAI:ID%%%%MLAI:PART%%%%MLAI:AT%%>%%MLAI:WORDS%%</{name}>" for name in ("h2", "h3", "h4")},
    "p": "<p%%MLAI:PART%%%%MLAI:AT%%>%%MLAI:WORDS%%</p>",
    "ul": "<ul%%MLAI:PART%%>%%MLAI:INNER%%</ul>", "ol": "<ol%%MLAI:PART%%>%%MLAI:INNER%%</ol>",
    "li": "<li%%MLAI:PART%%%%MLAI:AT%%>%%MLAI:WORDS%%</li>",
    "quote": "<blockquote%%MLAI:PART%%>%%MLAI:INNER%%</blockquote>", "quote-p": "<p%%MLAI:AT%%>%%MLAI:WORDS%%</p>",
    "table": "<table%%MLAI:PART%%><thead>%%MLAI:HEAD%%</thead><tbody>%%MLAI:ROWS%%</tbody></table>",
    "tr": "<tr>%%MLAI:INNER%%</tr>", "th": "<th%%MLAI:AT%%>%%MLAI:WORDS%%</th>", "td": "<td%%MLAI:AT%%>%%MLAI:WORDS%%</td>",
    "picture": '<p%%MLAI:PART%%><img src="%%MLAI:SRC%%" alt="%%MLAI:ALT%%"></p>',
    "caption": "<p%%MLAI:PART%%><em%%MLAI:AT%%>%%MLAI:WORDS%%</em></p>",
    "code": "<pre%%MLAI:PART%%><code%%MLAI:AT%%>%%MLAI:WORDS%%</code></pre>",
    "strong": "<strong>%%MLAI:WORDS%%</strong>", "em": "<em>%%MLAI:WORDS%%</em>",
    "a": '<a href="%%MLAI:HREF%%">%%MLAI:WORDS%%</a>', "mono": "<code>%%MLAI:WORDS%%</code>",
}
_PLAIN_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>%%MLAI:TITLE%%</title>
<style>
:root{color-scheme:light}*{box-sizing:border-box}
body{margin:0;background:#fff;color:#1c1c1a;font:1.125rem/1.7 Georgia,"Times New Roman",serif;-webkit-text-size-adjust:100%}
main{max-width:44rem;margin:0 auto;padding:2.5rem 1.25rem 6rem}
h1,h2,h3,h4,.about,th{font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;line-height:1.25}
h1{font-size:clamp(1.9rem,5vw,2.75rem);letter-spacing:-.02em;margin:0 0 1rem}
h2{font-size:1.6rem;margin:2.75rem 0 .75rem}h3{font-size:1.25rem;margin:2rem 0 .5rem}h4{font-size:1.05rem;margin:1.5rem 0 .5rem}
.lead{font-size:1.25rem;line-height:1.55;color:#55554f;margin:0 0 1.25rem}.about{font-size:.95rem;color:#6a6a63;margin:0 0 2rem}
p,ul,ol,blockquote,table,pre{margin:0 0 1.25rem}li{margin:.35rem 0}img{max-width:100%;height:auto;display:block;border-radius:.35rem}
.main-picture{margin:0 0 2rem}a{color:#1f56c3}blockquote{border-left:.25rem solid #d8d8d0;padding:.1rem 0 .1rem 1.25rem}
table{border-collapse:collapse;width:100%;font-size:1rem}th,td{border-bottom:1px solid #ddd;padding:.6rem .75rem .6rem 0;text-align:left;vertical-align:top}
pre{background:#f5f5f1;padding:1rem;overflow:auto;border-radius:.35rem;font-size:.95rem}
</style></head><body><main>
<h1 data-part="title" data-at="text">%%MLAI:TITLE%%</h1>
<p class="lead" data-part="description" data-at="text">%%MLAI:DESCRIPTION%%</p>
<!--mlai:if author--><p class="about">By <span data-part="author" data-at="name">%%MLAI:AUTHOR-NAME%%</span></p><!--mlai:end-->
<!--mlai:if main-picture--><p class="main-picture" data-part="main-picture"><img src="%%MLAI:MAIN-PICTURE%%" alt="%%MLAI:MAIN-PICTURE-ALT%%"></p><!--mlai:end-->
%%MLAI:BODY%%
</main></body></html>
"""


class Look(NamedTuple):
    page: str
    blocks: Mapping[str, str]
    of_website: bool
    name: str = ""  # Tells one design of a website from the next. The plain page has none.


PLAIN = Look(_PLAIN_PAGE, PLAIN_BLOCKS, False)


class _Shape(HTMLParser):
    """Whether an example closes every tag it opens, so that it cannot swallow what follows it."""

    _EMPTY = frozenset({"area", "br", "col", "embed", "hr", "img", "input", "link", "meta", "path", "source", "track", "wbr"})

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.open, self.whole = [], True

    def handle_starttag(self, tag, attrs):
        if tag not in self._EMPTY:
            self.open.append(tag)

    def handle_startendtag(self, tag, attrs):
        pass

    def handle_endtag(self, tag):
        if tag not in self._EMPTY:
            self.whole = self.whole and bool(self.open) and self.open.pop() == tag


def _usable(name: str, example) -> bool:
    if not isinstance(example, str) or len(example) > 60_000 or name not in NEEDED:
        return False
    found = MARKER.findall(example)
    if any(found.count(marker) != 1 and not (marker == "ALT" and "ALT" in found) for marker in NEEDED[name]):
        return False  # Some websites write what a picture shows under it as well.
    shape = _Shape()
    shape.feed(MARKER.sub("", example))
    shape.close()
    return shape.whole and not shape.open


def read(saved: Optional[bytes]) -> Look:
    """The saved look of a website. A missing or damaged one gives the plain page: it never stops an article."""
    if not saved:
        return PLAIN
    try:
        if len(saved) > LARGEST:
            raise ValueError("too large")
        with gzip.GzipFile(fileobj=io.BytesIO(bytes(saved))) as file:
            raw = file.read(LARGEST_OPEN + 1)
        if len(raw) > LARGEST_OPEN:
            raise ValueError("too large")
        look = json.loads(raw)
        page = look["page"]
        if look.get("v") != 1 or not isinstance(page, str) or page.count("%%MLAI:BODY%%") != 1 or "%%MLAI:TITLE%%" not in page:
            raise ValueError("the article has no place in it")
    except (ValueError, KeyError, TypeError, OSError, EOFError) as problem:
        logger.warning("The saved look of a website could not be used: %s", problem)
        return PLAIN
    # Nothing of the website may run or send the reader elsewhere. The page's own rules say so too.
    page = re.sub(r"<meta\b[^>]*http-equiv[^>]*>|<base\b[^>]*>|<script\b.*?</script\s*>", "", page, flags=re.I | re.S)
    examples = look.get("blocks") if isinstance(look.get("blocks"), dict) else {}
    return Look(page, {**PLAIN_BLOCKS, **{name: text for name, text in examples.items() if _usable(name, text)}}, True,
                hashlib.sha256(bytes(saved)).hexdigest()[:16])


def filled(template: str, values: Mapping[str, str]) -> str:
    """Fill every marker in one pass, so that words which look like a marker stay words. Values are HTML."""
    return MARKER.sub(lambda found: values.get(found.group(1), ""), template)


def plain(text: str) -> str:
    return escape(text or "", quote=True)
