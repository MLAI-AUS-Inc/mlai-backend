"""How to take our work out of a website's code without us: for a founder whose GitHub access is gone, or who left and kept
the articles.

It is plain text that a person can follow and that a coding agent can be given. It comes from the same list of changes
that a worker goes by, so it names exactly what we added.
"""
from __future__ import annotations

from difflib import SequenceMatcher
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Sequence
from urllib.parse import quote

from . import ways_out
from .changes import contents_of
from .models import WebsiteChange
from .publishing import Website

_MOST_LINES = 200               # Of one file. A longer list helps nobody.


class _Step(NamedTuple):
    """One file as it was before us and after us. None: it wasn't there."""

    before: Optional[bytes]
    after: Optional[bytes]
    text: bool
    commit: str                 # Where their history still has it as it was before.


def said(website: Website) -> str:
    """The whole text, or nothing when nothing of ours is there."""
    on, repository = website.on, website.connection.github_repo if website.connection else ""
    gone, back, changed = [], [], []
    for path, steps in sorted(_files(on).items()):
        if steps[0].before is None:
            gone.append(f"- `{path}`")
        elif steps[-1].after is None or not steps[-1].text:
            before = f"https://github.com/{repository}/blob/{steps[0].commit}/{quote(path)}"
            back.append(f"- `{path}` ([as it was]({before}))" if steps[0].commit else f"- `{path}`")
        elif lines := _lines(path, steps):
            changed.append(lines)
    if not (gone or back or changed):
        return ""
    pages = [f"- `{page}`" for page in sorted({page for row in on for page in row.made.get("addresses") or ()})]
    return "\n\n".join([
        f"# Take out what MLAI added to {repository}",
        f"This takes out {ways_out.named(ways_out.going(website, disconnects=True))}. You can do it yourself, or give this whole text to your coding agent. Everything "
        "else in your code stays as it is. If you wrote something of your own in one of these places, keep it.",
        *_part("Delete these files", gone), *_part("Put these files back as they were before", back),
        *(["## Change these files", *changed] if changed else ()), *_part("Take out your own links to these pages, because they are gone now", pages),
        "## At the end", "Build your website and look at it before you put it live."]) + "\n"


def _part(title: str, rows: Sequence[str]) -> List[str]:
    return [f"## {title}", "\n".join(rows)] if rows else []


def _files(on: Sequence[WebsiteChange]) -> Dict[str, List[_Step]]:
    """What we did to each file, from first to last. Two changes that follow each other are one."""
    found: Dict[str, List[_Step]] = {}
    names: Dict[str, Optional[str]] = {}
    for each in on:                     # One at a time, because each brings its pictures.
        row = WebsiteChange.objects.only("contents", "made", "landed").get(pk=each.pk)
        contents, commit = contents_of(row), str(row.landed.get("parent") or row.made.get("base_commit") or "")
        for file in row.landed.get("files") or row.made.get("files") or ():
            path, before, after = file["path"], file.get("before"), file.get("after")
            step = _Step(_side(file, before, contents), _side(file, after, contents), bool(file.get("text")), commit)
            steps = found.setdefault(path, [])
            if steps and names[path] == (before and before["sha"]):
                steps[-1] = step._replace(before=steps[-1].before, commit=steps[-1].commit)
            else:
                steps.append(step)
            names[path] = after and after["sha"]
    return {path: steps for path, steps in found.items() if not (steps[0].before is None and steps[-1].after is None)}


def _side(file: Mapping[str, Any], side: Optional[Mapping[str, Any]], contents: Mapping[str, bytes]) -> Optional[bytes]:
    """The file as it was there. A picture's bytes are never shown, so they aren't kept."""
    return None if not side else contents.get(side["sha"], b"") if file.get("text") else b""


def _lines(path: str, steps: Sequence[_Step]) -> str:
    """The lines to take out of one file, and those to put back."""
    parts, most = [f"### `{path}`"], _MOST_LINES
    for step in steps:
        before, after = ((each or b"").decode("utf-8", "replace").splitlines() for each in (step.before, step.after))
        for what, old_from, old_to, new_from, new_to in SequenceMatcher(None, before, after, autojunk=False).get_opcodes():
            ours, theirs = after[new_from:new_to], before[old_from:old_to]
            if what == "equal" or most < 0:
                continue
            most -= len(ours) + len(theirs)
            if ours:
                parts.append(_block(f"Take out (near line {new_from + 1}):", ours))
            if theirs:
                parts.append(_block("Put this in its place:" if ours else f"Put this back (near line {new_from + 1}):", theirs))
    if most < 0:
        parts.append("There is more in this file. Compare it with how it was before, in the history on GitHub.")
    return "\n\n".join(parts) if len(parts) > 1 else ""


def _block(title: str, lines: Sequence[str]) -> str:
    longest = max((len(line) - len(line.lstrip("`")) for line in lines), default=0)
    fence = "`" * max(3, longest + 1)
    return "\n".join([title, "", fence, *lines, fence])
