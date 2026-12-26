"""How an article changes: what a founder can do to it, and how to take it back.

``changed`` applies a list of commands to a copy of the article, all or none.
It also returns the difference, part by part, with the words before and after.
That difference is kept, so undo puts back exactly what was there without
knowing which command made it.
"""
from __future__ import annotations

from copy import deepcopy
from html import unescape
from os.path import splitext
import re
from typing import Any, Dict, Iterable, List, Mapping, NamedTuple, Optional, Sequence, Set

from . import inline
from .document import (AUTHOR_FIELDS, BUTTON, CODE, FILE, HEADING, ID, LIST, LONGEST, MAX_DOCUMENT, MAX_PARTS, NotAnArticle,
                       PICTURE, QUESTION, QUOTE, SOURCE, TEXT, checked_author, checked_part, checked_picture, line, new_id,
                       position, topics_of, web_name, whole_line)

MAX_COMMANDS = 200
_DETAILS = ("title", "description", "seo_title", "slug", "topics", "author", "main_picture", "notes")


class NoSuchPart(LookupError):
    """The part is no longer in the article. Someone else took it out."""


class Changed(NamedTuple):
    document: Dict[str, Any]
    change: Dict[str, Any]

    @property
    def touched(self) -> Set[str]:
        return touched(self.change)


def touched(change: Mapping) -> Set[str]:
    """Everything a change altered, to see whether two changes meet."""
    return {*change.get("parts", {}), *(f"about:{name}" for name in change.get("about", {})),
            *(f"picture:{name}" for name in change.get("pictures", {}))}


def _part(document: Mapping, part_id: Any) -> Dict[str, Any]:
    index = position(document, part_id) if isinstance(part_id, str) else -1
    if index < 0:
        raise NoSuchPart("That part is no longer in the article.")
    return document["parts"][index]


def _kept(document: Mapping, part: Mapping) -> Optional[Dict[str, Any]]:
    return checked_part(part, pictures=document["pictures"], files=document["files"])


def _set_words(document: Dict[str, Any], command: Mapping) -> None:
    """New words for one piece of text, as edited on the page."""
    part_id, at, html = command.get("part"), command.get("at", "text"), command.get("html")
    if not isinstance(html, str) or not isinstance(at, str) or len(html) > MAX_DOCUMENT:
        raise NotAnArticle("That change could not be read.")
    if part_id in ("title", "description"):
        text = whole_line(inline.words_of_html(html), longest=LONGEST[part_id])
        if part_id == "title" and not text:
            raise NotAnArticle("An article needs a title.")
        document[part_id] = text
        return
    if part_id == "author":
        if at not in AUTHOR_FIELDS[:3]:
            raise NotAnArticle("That change could not be read.")
        document["author"] = checked_author({**document["author"], at: whole_line(inline.words_of_html(html), longest=LONGEST[at])},
                                            pictures=document["pictures"])
        return
    if part_id == "main-picture":
        _describe(document, document["main_picture"], at, html)
        return
    part = _part(document, part_id)
    text = inline.from_html(html)
    name, _, rest = at.partition(".")
    if part["kind"] == PICTURE:
        _describe(document, part["picture"], at, html)
        return
    if name in ("text", "question") and not rest and isinstance(part.get(name), str):
        part[name] = html_code(html) if part["kind"] == CODE else (
            whole_line(inline.words(text)) if name == "question" or part["kind"] in (BUTTON, SOURCE, FILE) else text)
    else:
        holder: Any = part.get(name)
        steps = rest.split(".") if rest else []
        if not steps or any(not step.isdigit() for step in steps) or len(steps) != (2 if name == "rows" else 1):
            raise NotAnArticle("That change could not be read.")
        for step in steps[:-1]:
            holder = holder[int(step)] if isinstance(holder, list) and int(step) < len(holder) else None
        if not isinstance(holder, list) or int(steps[-1]) >= len(holder):
            raise NoSuchPart("That line is no longer in the article.")
        holder[int(steps[-1])] = text
    _put(document, part)


def _describe(document: Dict[str, Any], picture: str, at: str, html: str) -> None:
    if picture not in document["pictures"] or at not in ("alt", "caption"):
        raise NotAnArticle("That change could not be read.")
    document["pictures"][picture][at] = whole_line(inline.words_of_html(html))


def html_code(html: str) -> str:
    """Code keeps its line breaks and spaces."""
    html = re.sub(r"<br\s*/?>|</(?:div|p)>", "\n", inline.with_addresses(html), flags=re.I)
    return unescape(re.sub(r"<[^>]*>", "", html)).replace("\u00a0", " ")


def _put(document: Dict[str, Any], part: Mapping) -> None:
    """Keep a changed part. A part left with nothing to read goes away."""
    index = position(document, part["id"])
    kept = _kept(document, part)
    document["parts"][index:index + 1] = [kept] if kept else []


def _place(document: Mapping, after: Any) -> int:
    if after in (None, ""):
        return 0
    index = position(document, after) if isinstance(after, str) else -1
    if index < 0:
        raise NoSuchPart("The part before it is no longer in the article.")
    return index + 1


def _from_page(part: Any) -> Dict[str, Any]:
    """A part made on the page: its words arrive as HTML."""
    if not isinstance(part, Mapping):
        raise NotAnArticle("That change could not be read.")
    part = dict(part)
    if part.pop("html", None) is True:
        for name in ("text", "items", "head"):
            if isinstance(part.get(name), str):
                part[name] = inline.from_html(part[name])
            elif isinstance(part.get(name), list):
                part[name] = [inline.from_html(item) if isinstance(item, str) else "" for item in part[name]]
        if isinstance(part.get("rows"), list):
            part["rows"] = [[inline.from_html(cell) if isinstance(cell, str) else "" for cell in row] if isinstance(row, list) else row
                            for row in part["rows"]]
    return part


def _add(document: Dict[str, Any], command: Mapping) -> None:
    part = _from_page(command.get("part"))
    if len(document["parts"]) >= MAX_PARTS:
        raise NotAnArticle("This article has too many parts.")
    if position(document, str(part.get("id"))) >= 0:
        raise NotAnArticle("That part is already in the article.")
    kept = _kept(document, part)
    if kept:
        document["parts"].insert(_place(document, command.get("after")), kept)


def _remove(document: Dict[str, Any], command: Mapping) -> None:
    if command.get("part") == "main-picture":
        document["main_picture"] = ""
        return
    part = _part(document, command.get("part"))
    document["parts"].remove(part)


def _move(document: Dict[str, Any], command: Mapping) -> None:
    part = _part(document, command.get("part"))
    if command.get("after") == part["id"]:
        return
    document["parts"].remove(part)
    document["parts"].insert(_place(document, command.get("after")), part)


def _set(document: Dict[str, Any], command: Mapping) -> None:
    """New values for some fields of a part, such as all lines of a list."""
    values = _from_page(command.get("values"))
    part = _part(document, command.get("part"))
    if not values or not set(values) <= {"items", "head", "rows", "ordered", "level", "link", "language"} & set(part):
        raise NotAnArticle("That change could not be read.")
    _put(document, {**part, **values})


def _lines(part: Mapping) -> List[str]:
    if part["kind"] in (TEXT, HEADING):
        return [part["text"]]
    if part["kind"] == QUESTION:
        return [inline.from_plain(part["question"]), *part["items"]]
    if part["kind"] in (LIST, QUOTE):
        return list(part["items"])
    raise NotAnArticle("That part cannot be changed into something else.")


def _become(document: Dict[str, Any], command: Mapping) -> None:
    """The same words as another kind of part, such as a paragraph that becomes a heading."""
    part, kind = _part(document, command.get("part")), command.get("kind")
    first, *rest = _lines(part)
    if kind == LIST:
        new = [{"id": part["id"], "kind": LIST, "ordered": command.get("ordered") is True, "items": [first, *rest]}]
    elif kind == QUOTE:
        new = [{"id": part["id"], "kind": QUOTE, "items": [first, *rest]}]
    elif kind == QUESTION:
        new = [{"id": part["id"], "kind": QUESTION, "question": inline.words(first), "items": rest}]
    elif kind in (TEXT, HEADING):
        new = [{"id": part["id"], "kind": kind, "level": command.get("level"), "text": first},
               *({"id": new_id(), "kind": TEXT, "text": text} for text in rest)]
    else:
        raise NotAnArticle("That change could not be read.")
    index = position(document, part["id"])
    document["parts"][index:index + 1] = [kept for kept in (_kept(document, item) for item in new) if kept]


def _about(document: Dict[str, Any], command: Mapping) -> None:
    """The details around the article: its address, search title, topics and author."""
    values = command.get("values")
    if not isinstance(values, Mapping) or not values or not set(values) <= {"seo_title", "slug", "topics", "author", "description"}:
        raise NotAnArticle("That change could not be read.")
    if "seo_title" in values:
        document["seo_title"] = line(values["seo_title"], longest=LONGEST["seo_title"])
    if "description" in values:
        document["description"] = line(values["description"], longest=LONGEST["description"])
    if "slug" in values:
        document["slug"] = web_name(values["slug"], title=document["title"])
    if "topics" in values:
        document["topics"] = topics_of(values["topics"])
    if "author" in values:
        document["author"] = checked_author({**document["author"], **(values["author"] if isinstance(values["author"], Mapping) else {})},
                                            pictures=document["pictures"])


def _settle(document: Dict[str, Any], command: Mapping) -> None:
    """The founder looked at a sentence that was marked and says it is right as it is."""
    part, about = command.get("part"), command.get("words")
    left = [note for note in document["notes"] if (note["part"], note["words"]) != (part, about)]
    if len(left) == len(document["notes"]):
        raise NoSuchPart("That note is already gone.")
    document["notes"] = left


def _show_picture(document: Dict[str, Any], command: Mapping) -> None:
    """Show another picture that already belongs to this article."""
    if command.get("picture") not in document["pictures"]:
        raise NotAnArticle("That picture is missing.")
    if command.get("part") == "main-picture":
        document["main_picture"] = command["picture"]
        return
    part = _part(document, command.get("part"))
    if part["kind"] != PICTURE:
        raise NotAnArticle("That part is not a picture.")
    part["picture"] = command["picture"]


def _keep_picture(document: Dict[str, Any], command: Mapping) -> None:
    key = command.get("id")
    if not isinstance(key, str) or not ID.fullmatch(key) or key in document["pictures"]:
        raise NotAnArticle("That picture could not be kept.")
    kept, taken = checked_picture(key, command.get("picture")), {picture["name"] for picture in document["pictures"].values()}
    # They become files in one folder of the founder's repository.
    stem, ending = splitext(kept["name"])
    for count in range(2, len(taken) + 2):
        if kept["name"] in taken:
            kept["name"] = f"{stem}-{count}{ending}"
    document["pictures"][key] = kept


def _instead(document: Dict[str, Any], command: Mapping) -> None:
    """Other parts in the place of one. The first of the same kind goes on as that part, and its notes stay with it."""
    old, parts = _part(document, command.get("part")), [dict(part) for part in command["parts"]]
    if len(document["parts"]) + len(parts) > MAX_PARTS:
        raise NotAnArticle("This article has too many parts.")
    index = position(document, old["id"])
    above = next((part["level"] for part in reversed(document["parts"][:index]) if part["kind"] == HEADING), 2)
    for part in parts:
        if part["kind"] == HEADING:
            part["level"] = old.get("level", above)
    goes_on = next((part for part in parts if part["kind"] == old["kind"]), parts[0] if parts else {})
    goes_on["id"] = old["id"]
    document["parts"][index:index + 1] = [kept for kept in (_kept(document, part) for part in parts) if kept]


def in_paragraphs(part_id: str, texts: Sequence[str]) -> List[Dict[str, Any]]:
    """The commands that put these paragraphs in the place of one."""
    first, *more = texts
    commands: List[Dict[str, Any]] = [{"do": "words", "part": part_id, "at": "text", "html": inline.to_html(first)}]
    after = part_id
    for text in more:
        added = new_id()
        commands.append({"do": "add", "after": after, "part": {"id": added, "kind": TEXT, "text": text}})
        after = added
    return commands


# What the founder's app may send.
COMMANDS = {"words": _set_words, "add": _add, "remove": _remove, "move": _move, "set": _set, "become": _become, "about": _about,
            "show-picture": _show_picture, "settle": _settle}
# What only this server does, with what the writer or the picture maker gave it.
OWN_COMMANDS = {**COMMANDS, "keep-picture": _keep_picture, "instead": _instead}


def changed(document: Mapping, commands: Sequence[Mapping], *, own: bool = False) -> Changed:
    """Apply every command, or raise and change nothing."""
    if not isinstance(commands, (list, tuple)) or not 1 <= len(commands) <= MAX_COMMANDS:
        raise NotAnArticle("That change could not be read.")
    after = deepcopy(dict(document))
    known = OWN_COMMANDS if own else COMMANDS
    for command in commands:
        action = known.get(command.get("do")) if isinstance(command, Mapping) and isinstance(command.get("do"), str) else None
        if action is None:
            raise NotAnArticle("That change could not be read.")
        action(after, command)
    return Changed(after, difference(document, after))


def difference(before: Mapping, after: Mapping) -> Dict[str, Any]:
    """What is not the same in two forms of one article."""
    old, new = ({part["id"]: part for part in document["parts"]} for document in (before, after))
    change: Dict[str, Any] = {}
    parts = {key: {"before": old.get(key), "after": new.get(key)} for key in dict.fromkeys([*old, *new]) if old.get(key) != new.get(key)}
    if parts:
        change["parts"] = parts
    if list(old) != list(new):
        change["order"] = {"before": list(old), "after": list(new)}
    about = {key: {"before": before[key], "after": after[key]} for key in _DETAILS if before[key] != after[key]}
    if about:
        change["about"] = about
    pictures = {key: {"before": before["pictures"].get(key), "after": after["pictures"].get(key)}
                for key in dict.fromkeys([*before["pictures"], *after["pictures"]])
                if before["pictures"].get(key) != after["pictures"].get(key)}
    if pictures:
        change["pictures"] = pictures
    return change


def _ordered(current: List[str], wanted: List[str]) -> List[str]:
    """``wanted`` order for the ids it names; any other id stays behind the one it follows now."""
    result = [key for key in wanted if key in set(current)]
    for index, key in enumerate(current):
        if key not in result:
            result.insert(result.index(current[index - 1]) + 1 if index else 0, key)
    return result


def put_back(document: Mapping, change: Mapping) -> Changed:
    """Take one change back. Everything else in the article stays. Taking back an undo makes the change again."""
    result = deepcopy(dict(document))
    for key, value in change.get("pictures", {}).items():
        # A picture is only ever added. It is kept after an undo so that a redo can show it again.
        if value["before"] is not None:
            result["pictures"][key] = deepcopy(value["before"])
    for key, value in change.get("about", {}).items():
        result[key] = deepcopy(value["before"])
    parts = {part["id"]: part for part in result["parts"]}
    current = list(parts)
    for key, value in change.get("parts", {}).items():
        if value["before"] is None:
            parts.pop(key, None)
        else:
            parts[key] = deepcopy(value["before"])
    present = [key for key in current if key in parts] + [key for key in parts if key not in current]
    wanted = change.get("order", {}).get("before")
    result["parts"] = [parts[key] for key in (_ordered(present, wanted) if wanted else present)]
    return Changed(result, difference(document, result))


def next_to_undo(history: Iterable[Mapping]) -> Optional[int]:
    """The number of the newest change that is still in the article. ``history`` is newest first."""
    skipped: Set[int] = set()
    for entry in history:
        if entry["number"] in skipped:
            continue
        if entry.get("takes_back"):
            skipped.add(entry["takes_back"])
            continue
        return entry["number"]
    return None


def next_to_redo(history: Iterable[Mapping]) -> Optional[int]:
    """The number of the newest undo that can itself be taken back: nothing new was changed since."""
    skipped: Set[int] = set()
    for entry in history:
        if entry["number"] in skipped:
            continue
        if entry.get("kind") == "redo":
            skipped.add(entry["takes_back"])
            continue
        return entry["number"] if entry.get("kind") == "undo" else None
    return None
