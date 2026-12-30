"""The words of one part of an article: stored as Markdown, edited as HTML.

A paragraph, list item or table cell is kept as a small, strict piece of
Markdown: bold, italic, links, code and line breaks. The page shows it as HTML,
the founder edits that HTML, and ``from_html`` turns the result back into the
same strict Markdown.

Founders' websites read this Markdown with many different programs, so text is
written in the form they all agree on. Every result is read back before it is
returned: formatting that would not survive is dropped, words never are.
"""
from __future__ import annotations

from functools import lru_cache
from html import escape
from html.parser import HTMLParser
import re
from typing import Iterable, List, NamedTuple
from urllib.parse import quote, urlsplit

from markdown_it import MarkdownIt
from markdown_it.common.normalize_url import normalizeLink

MAX_LINK = 2_000
_BREAK = "\n"
_SKIPPED = frozenset({
    "script", "style", "template", "title", "svg", "math", "iframe", "object", "noscript", "textarea", "select", "head",
})
_BLOCKS = frozenset({
    "address", "article", "aside", "blockquote", "dd", "div", "dl", "dt", "figcaption", "figure", "footer", "h1", "h2",
    "h3", "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p", "pre", "section", "table", "td", "th", "tr", "ul",
})
_STRONG, _EM, _CODE = "strong", "em", "code"
_MARK_TAGS = {"strong": _STRONG, "b": _STRONG, "em": _EM, "i": _EM, "code": _CODE, "kbd": _CODE, "samp": _CODE, "tt": _CODE}
_NOTHING_WIDE = re.compile("[\u200b\u2060\ufeff\u00ad]")
# Most sentences hold nothing that could mean formatting, so they need no reading back.
_PLAIN = re.compile(r"(?!(?:import|export|\d{1,9}[.)])(?: |$))[^\W_](?:[^\W_]| (?! )|[.,;!?'\"()%$\u2013\u2014\u2018\u2019\u201c\u201d\u2026-])*(?<! )|")
_WEB_ADDRESS = re.compile(r"https?://[^\s<>\"'`()\[\]{}|\\^]+[^\s<>\"'`()\[\]{}|\\^.,;:!?]")
# What Cloudflare puts in place of an e-mail address in a page that goes through it, with the address in code.
_COVER = re.compile(r"""<(a|span)\b[^>]*?\bdata-cfemail=["']?([0-9a-f]+)[^>]*>(.*?)</\1\s*>""", re.I | re.S)
_COVER_LINK = re.compile(r"""(?:https?://[^\s/"'<>]+)?/cdn-cgi/l/email-protection#([0-9a-f]+)""", re.I)
_COVER_WORDS = re.compile(r"\[email(?:\s|&nbsp;|&#160;)+protected\]", re.I)


class Run(NamedTuple):
    """Neighbouring characters with the same formatting."""

    text: str
    marks: frozenset
    link: str


@lru_cache(maxsize=1)
def _markdown():
    # Pictures are parts of their own, never part of a sentence.
    return MarkdownIt("commonmark", {"html": False, "linkify": False, "typographer": False}).disable("image")


def safe_link(value) -> str:
    """The address in one standard spelling when a reader may be sent to it, else an empty string."""
    allowed = _allowed_link(value)
    try:
        # Brackets and spaces are the characters that would end a Markdown link early.
        return normalizeLink(quote(allowed, safe="/:?#@!$&'*+,;=%~-._")) if allowed else ""
    except (ValueError, IndexError):
        return ""


def _allowed_link(value) -> str:
    if not isinstance(value, str):
        return ""
    value = re.sub(r"[\x00-\x20\x7f]+", "", value) if re.match(r"\s*[a-z][a-z0-9+.-]*:", value, re.I) else value.strip()
    if not value or len(value) > MAX_LINK or any(ord(char) < 32 for char in value):
        return ""
    try:
        parts = urlsplit(value)
    except ValueError:
        return ""
    if parts.scheme.lower() in {"http", "https"}:
        return value if parts.hostname and not parts.username and not parts.password else ""
    if parts.scheme.lower() in {"mailto", "tel"}:
        return value if parts.path else ""
    if parts.scheme or value.startswith("//") or value.startswith("\\"):
        return ""
    return value if value[0] in "/#?" else ""


class _Reader(HTMLParser):
    """Reads any HTML into runs. Tags it does not know keep their words."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.runs: List[Run] = []
        self.open: List[tuple] = []
        self.skipping: List[str] = []

    def handle_starttag(self, tag, attrs):
        if self.skipping:
            if tag == self.skipping[-1]:
                self.skipping.append(tag)
            return
        if tag in _SKIPPED:
            self.skipping.append(tag)
            return
        if tag == "br":
            self.runs.append(Run(_BREAK, frozenset(), ""))
            return
        if tag in _BLOCKS:
            self.runs.append(Run(_BREAK, frozenset(), ""))
        if tag in {"img", "input", "wbr", "hr", "source", "col", "meta", "link", "area", "embed", "base", "track"}:
            return
        attrs = dict(attrs)
        self.open.append((tag, _marks(tag, attrs.get("style") or ""), safe_link(attrs.get("href")) if tag == "a" else ""))

    def handle_startendtag(self, tag, attrs):
        if tag == "br" and not self.skipping:
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if self.skipping:
            if tag == self.skipping[-1]:
                self.skipping.pop()
            return
        for index in range(len(self.open) - 1, -1, -1):
            if self.open[index][0] == tag:
                del self.open[index:]
                break
        if tag in _BLOCKS:
            self.runs.append(Run(_BREAK, frozenset(), ""))

    def handle_data(self, data):
        if self.skipping or not data:
            return
        marks = frozenset().union(*(item[1] for item in self.open)) if self.open else frozenset()
        link = next((item[2] for item in reversed(self.open) if item[2]), "")
        # A line ending in the source is only a space; <br> is the real break.
        self.runs.append(Run(re.sub(r"[\t\n\r\f\v\u00a0]", " ", _NOTHING_WIDE.sub("", data)), marks, link))


def _marks(tag, style):
    style = style.lower().replace(" ", "")
    weight = re.search(r"font-weight:(bold|bolder|normal|lighter|\d+)", style)
    marks = {_MARK_TAGS[tag]} if tag in _MARK_TAGS else set()
    if weight:
        heavy = weight.group(1) in {"bold", "bolder"} or weight.group(1).isdigit() and int(weight.group(1)) >= 600
        marks = marks | {_STRONG} if heavy else marks - {_STRONG}
    if "font-style:italic" in style:
        marks.add(_EM)
    return frozenset(marks)


def _tidy_runs(runs: Iterable[Run]) -> List[Run]:
    """One canonical list: single spaces, no formatting on outer spaces, equal neighbours joined."""
    pieces: List[Run] = []
    for run in runs:
        for text in re.findall(r"[ \n]+|[^ \n]+", run.text):
            if text.strip(" \n"):
                pieces.append(run._replace(text=text))
                continue
            text = _BREAK if _BREAK in text else " "
            if pieces and not pieces[-1].text.strip(" \n"):
                if text == _BREAK:
                    pieces[-1] = pieces[-1]._replace(text=_BREAK)
            else:
                pieces.append(Run(text, frozenset(), ""))
    while pieces and not pieces[0].text.strip(" \n"):
        pieces.pop(0)
    while pieces and not pieces[-1].text.strip(" \n"):
        pieces.pop()
    for index, piece in enumerate(pieces):
        if not piece.text.strip(" \n"):
            before, after = pieces[index - 1], pieces[index + 1]
            marks = before.marks & after.marks
            if piece.text == _BREAK:
                marks -= {_CODE}
            pieces[index] = Run(piece.text, marks, before.link if before.link == after.link else "")
    linked: List[Run] = []
    for piece in _joined(pieces):
        linked.extend(_with_web_addresses(piece))
    return _joined(linked)


def _joined(pieces: Iterable[Run]) -> List[Run]:
    joined: List[Run] = []
    for piece in pieces:
        if joined and joined[-1].marks == piece.marks and joined[-1].link == piece.link:
            joined[-1] = piece._replace(text=joined[-1].text + piece.text)
        else:
            joined.append(piece)
    return joined


def _with_web_addresses(run: Run) -> List[Run]:
    """An address typed as plain text becomes a link: some websites link it by themselves, some never do."""
    if run.link or _CODE in run.marks or "://" not in run.text:
        return [run]
    parts, position = [], 0
    for match in _WEB_ADDRESS.finditer(run.text):
        if not safe_link(match.group()):
            continue
        if match.start() > position:
            parts.append(run._replace(text=run.text[position:match.start()]))
        parts.append(run._replace(text=match.group(), link=match.group()))
        position = match.end()
    if position < len(run.text):
        parts.append(run._replace(text=run.text[position:]))
    return parts


def _uncovered(code: str) -> str:
    """The first byte is the key to all others."""
    if len(code) % 2 or len(code) < 4:
        return ""
    key, *hidden = bytes.fromhex(code)
    return escape(bytes(byte ^ key for byte in hidden).decode("utf-8", errors="replace"))


def with_addresses(html: str) -> str:
    """The e-mail addresses a founder wrote, where Cloudflare covered them on the way to the page that was edited.

    Our own pages ask it not to. A page that was open before, or words from another website, can still hold such
    a cover, and saving it would put a dead link and "[email protected]" on a founder's website.
    """
    if "cfemail" not in html and "email-protection" not in html:
        return html
    html = _COVER.sub(lambda cover: _COVER_WORDS.sub(lambda _: _uncovered(cover[2]), cover[3]), html)
    return _COVER_LINK.sub(lambda link: f"mailto:{_uncovered(link[1])}", html)


def _read(html: str) -> List[Run]:
    reader = _Reader()
    reader.feed(with_addresses(html or ""))
    reader.close()
    return _tidy_runs(reader.runs)


def _escaped(text: str) -> str:
    text = re.sub(r"([\\`*_\[\]{}])", r"\\\1", text)
    text = re.sub(r"&(?=#?\w+;)", "&amp;", text)
    # Written as references because a backslash before these is shown by some readers.
    return text.replace("<", "&lt;").replace("~", "&#126;").replace("|", "&#124;")


_LINE_STARTS = (
    (re.compile(r"#{1,6}(?= |$)"), lambda m: "\\" + m.group()),
    (re.compile(r"[-+](?= |$)"), lambda m: "\\" + m.group()),
    (re.compile(r"(\d{1,9})([.)])(?= |$)"), lambda m: f"{m.group(1)}\\{m.group(2)}"),
    (re.compile(r"-+ *$"), lambda m: "\\" + m.group()),
    (re.compile(r"=+ *$"), lambda m: "&#61;" + m.group()[1:]),
    (re.compile(r">"), lambda m: "&gt;"),
    (re.compile(r":(?=[: ])"), lambda m: "\\:"),
    # MDX reads a paragraph that starts with these words as program code.
    (re.compile(r"(import|export)(?= )"), lambda m: f"&#{ord(m.group()[0])};{m.group()[1:]}"),
)


def _guarded(line: str) -> str:
    for pattern, replacement in _LINE_STARTS:
        match = pattern.match(line)
        if match:
            return replacement(match) + line[match.end():]
    return line


def _code(text: str) -> str:
    text = text.replace(_BREAK, " ")
    fence = "`" * (max((len(run) for run in re.findall(r"`+", text)), default=0) + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _write(runs: List[Run], italic: str) -> str:
    symbols = {_STRONG: "**", _EM: italic}
    out: List[str] = []
    open_marks: List = []

    def wanted(run):
        return {*(mark for mark in run.marks if mark != _CODE), *([("link", run.link)] if run.link else [])}

    def lasting(mark, start):
        end = start
        while end < len(runs) and mark in wanted(runs[end]):
            end += 1
        return end

    def close(mark):
        out.append(f"]({mark[1]})" if isinstance(mark, tuple) else symbols[mark])

    for index, run in enumerate(runs):
        now = wanted(run)
        kept = 0
        while kept < len(open_marks) and open_marks[kept] in now:
            kept += 1
        while len(open_marks) > kept:
            close(open_marks.pop())
        fresh = sorted((mark for mark in now if mark not in open_marks), key=lambda mark: (-lasting(mark, index), str(mark)))
        for mark in fresh:
            out.append("[" if isinstance(mark, tuple) else symbols[mark])
            open_marks.append(mark)
        out.append(_code(run.text) if _CODE in run.marks else _escaped(run.text))
    while open_marks:
        close(open_marks.pop())
    lines = "".join(out).split(_BREAK)
    return "  \n".join(_guarded(line) for line in lines)


def _without(runs: List[Run], *dropped: str) -> List[Run]:
    return _joined(run._replace(marks=run.marks - set(dropped), link="" if "link" in dropped else run.link) for run in runs)


def _markdown_of(runs: List[Run]) -> str:
    if not runs:
        return ""
    simpler = [(_EM,), (_STRONG,), (_STRONG, _EM), (_STRONG, _EM, _CODE), (_STRONG, _EM, _CODE, "link")]
    attempts = [(runs, "*"), (runs, "_"), *((_tidy_runs(_without(runs, *marks)), "*") for marks in simpler)]
    for candidate, italic in attempts:
        written = _write(candidate, italic)
        if _read(to_html(written)) == candidate:
            return written
    return _write(_without(runs, _STRONG, _EM, _CODE, "link"), "*")


def to_html(markdown: str) -> str:
    """Show one part's words as HTML."""
    return _markdown().renderInline(markdown or "").replace("<br>\n", "<br>").replace("<br />\n", "<br>")


def from_html(html: str) -> str:
    """Turn edited HTML into this module's strict Markdown. Unknown tags keep their words."""
    return _markdown_of(_read(html))


def from_plain(text: str) -> str:
    """Plain words written so that none of their characters count as formatting."""
    return _markdown_of(_tidy_runs([Run(text or "", frozenset(), "")]))


def tidy(markdown: str) -> str:
    """The strict form of Markdown that came from somewhere else."""
    return markdown if _PLAIN.fullmatch(markdown) else from_html(to_html(markdown))


def words(markdown: str) -> str:
    """Only the words, without formatting."""
    return words_of_html(to_html(markdown))


def words_of_html(html: str) -> str:
    """The words of some HTML on one line, for places that cannot hold formatting."""
    return " ".join("".join(run.text for run in _read(html)).split())
