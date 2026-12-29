"""The list of changes, as it is saved and as it is sent.

Every change we made to a founder's code is one row, with the files before and after. That list is what publishing adds
to and what disconnecting takes off again, so nothing here ever forgets a row.
"""
from __future__ import annotations

import base64
import json
from typing import Any, Dict, Iterable, List, Mapping, Sequence
from uuid import UUID
import zlib

from django.db.models import Max

from .models import WebsiteChange
from .presentation import ARTICLE_COMPONENTS, proved_change

MOST_BYTES = 6 * 1024 * 1024            # Of one change, compressed.
_MOST_UNPACKED = 64 * 1024 * 1024
_SENT = ("kind", "article_id", "article_version", "replaces", "takes_out", "on_top_of", "state", "made", "check", "approved",
         "landed", "imported")
_ROUTING = ("presentation_schema", "presentation_native")  # Only the backend can set these from the leased package.
_KEPT_AS = {"check": "checked"}         # Django has its own use for the word.


class NotAllowed(ValueError):
    """An answer that can't be saved as it is. Sending it again gives the same."""


def sent(row: WebsiteChange, *, contents: bool) -> Dict[str, Any]:
    """One row as the worker gets it. Without ``contents`` it can ask for them, unless there are none."""
    found = {"id": str(row.pk), "number": row.number, **{name: getattr(row, _KEPT_AS.get(name, name)) for name in _SENT}}
    found["check"] = {key: value for key, value in row.checked.items() if key not in _ROUTING}
    found["replaces"] = str(row.replaces) if row.replaces else None
    if contents or not row.contents:
        found["contents"] = base64.b64encode(bytes(row.contents)).decode()
    return found


def save(connection_id, changes: Sequence[Mapping[str, Any]], *, packages: Sequence[Mapping[str, Any]] = (), native: bool = False, directory: bool = False) -> None:
    """A row whose name is known is updated field by field, and how it landed field by field too. Any other row is added
    with the next number. Sending the same twice changes nothing."""
    if not changes:
        return
    enhanced = {(package["article_id"], package["version"]): package["presentation"]["schema"] for package in packages if "presentation" in package}
    names = [name_of(change.get("id")) for change in changes]
    known = {row.pk: row for row in WebsiteChange.objects.select_for_update().filter(pk__in=names)}
    number = WebsiteChange.objects.filter(connection_id=connection_id).aggregate(last=Max("number"))["last"] or 0
    for name, change in zip(names, changes):
        row = known.get(name)
        if row is None:
            number += 1
            row = known[name] = WebsiteChange(pk=name, connection_id=connection_id, number=number)
        elif row.connection_id != connection_id:
            raise NotAllowed("This change belongs to another website")
        had_proof = "presentation" in row.checked
        components = row.checked.get("presentation_schema") == ARTICLE_COMPONENTS
        was_native = row.checked.get("presentation_native") is True
        if "landed" in change:
            # Visitor evidence for a protected release is promoted once all targets agree.
            landed = {key: value for key, value in (change["landed"] or {}).items() if key not in ("directory_verified", "directory_target")}
            if directory:
                landed.pop("seen_live_at", None)
            change = {**change, "landed": landed}
        _update(row, change)
        schema = enhanced.get((row.article_id, row.article_version))
        # Retain the backend's routing evidence across worker updates, even after the
        # method is retired and the original article is no longer available to replay.
        if components or schema == ARTICLE_COMPONENTS:
            row.checked = {**row.checked, "presentation_schema": ARTICLE_COMPONENTS}
        if was_native or (schema and native):
            row.checked = {**row.checked, "presentation_native": True}
        if had_proof or schema:
            if not proved_change(row, schema):
                raise NotAllowed("This change is missing its checked article layout")
        row.save()


def name_of(value: Any) -> UUID:
    try:
        return UUID(str(value))
    except (KeyError, TypeError, ValueError):
        raise NotAllowed("A change needs its name") from None


def _update(row: WebsiteChange, change: Mapping[str, Any]) -> None:
    was_live = row.state == WebsiteChange.LIVE
    for name in _SENT:
        if name not in change:
            continue
        value = change[name]
        if name == "landed":
            value = {**row.landed, **(value or {})}
        elif name == "made" and was_live and value != row.made:
            raise NotAllowed("What a live change was made of never changes")
        elif name == "check":
            if value and not isinstance(value, Mapping):
                raise NotAllowed("A check needs its result")
            value = {key: field for key, field in (value or {}).items() if key not in _ROUTING}
        elif name in ("made", "approved"):
            value = value or {}
        elif name in ("takes_out", "on_top_of"):
            value = [str(each) for each in value or ()]
        elif name == "replaces":
            value = UUID(str(value)) if value else None
        elif name in ("article_id", "article_version"):
            value = str(value or "")
        setattr(row, _KEPT_AS.get(name, name), value)
    if row.kind not in WebsiteChange.KINDS or row.state not in WebsiteChange.STATES:
        raise NotAllowed(f"There is no change of the kind {row.kind!r} in the state {row.state!r}")
    if change.get("contents"):
        row.contents = read_bytes(change["contents"], most=MOST_BYTES)
    if row.state == WebsiteChange.LIVE and row.contents and (not was_live or change.get("contents")):
        row.contents = _to_keep(row)


def read_bytes(value: Any, *, most: int) -> bytes:
    """Bytes as they are sent: as text, in base64."""
    try:
        found = base64.b64decode(value, validate=True)
    except (TypeError, ValueError):
        raise NotAllowed("This could not be read") from None
    if len(found) > most:
        raise NotAllowed(f"This is larger than the {most // 1024 // 1024} MB we keep")
    return found


def contents_of(row: WebsiteChange) -> Dict[str, bytes]:
    """The files of a change by their Git name, as far as we keep them."""
    return {sha: base64.b64decode(data) for sha, data in _unpack(bytes(row.contents)).items()} if row.contents else {}


def _to_keep(row: WebsiteChange) -> bytes:
    """Once it is live, a picture we added needs only its name to be taken out again. Text is kept as it was before and
    after, for good, and so is a file of theirs that we replaced."""
    needed = {side["sha"] for file in row.made.get("files") or () for side, wanted in (
        (file.get("before"), file.get("text") or row.kind != WebsiteChange.REMOVAL), (file.get("after"), file.get("text"))) if side and wanted}
    there = _unpack(bytes(row.contents))
    return zlib.compress(json.dumps({sha: there[sha] for sha in sorted(needed & there.keys())}).encode())


def _unpack(packed: bytes) -> Dict[str, str]:
    reader = zlib.decompressobj()
    try:
        plain = reader.decompress(packed, _MOST_UNPACKED)
        if reader.unconsumed_tail:
            raise ValueError
        return dict(json.loads(plain))
    except (ValueError, zlib.error):
        raise NotAllowed("The contents of a change could not be read") from None


def what_is_on(rows: Iterable[WebsiteChange]) -> List[WebsiteChange]:
    """The changes that are on the website now, in the order they went on: live, and named by no live removal. An edited
    article has several, because taking it out means taking out how it went in and every edit since."""
    rows = list(rows)
    gone = {each for row in rows if row.kind == WebsiteChange.REMOVAL and row.state == WebsiteChange.LIVE for each in row.takes_out}
    there = [row for row in rows if row.state == WebsiteChange.LIVE and row.kind != WebsiteChange.REMOVAL and str(row.pk) not in gone]
    return sorted(there, key=lambda row: (str(row.landed.get("at") or ""), len(row.on_top_of), row.number))


def is_in_their_code(rows: Sequence[WebsiteChange]) -> bool:
    """Whether something we made is in the founder's code, or may be on its way there at this moment."""
    return any(row.state == WebsiteChange.PUBLISHING for row in rows) or any(row.made.get("files") for row in what_is_on(rows))
