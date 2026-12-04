"""Store immutable monthly source evidence under its original logical content hash."""
import hashlib
import json
import struct
import tempfile
from itertools import chain, groupby, islice

from django.db import transaction

from startup_updates.evidence_contract import content_hash
from startup_updates.models import MonthlyEvidenceFragment, MonthlyEvidenceSnapshot


FRAGMENT_BYTES = 24 * 1024
MARKER = "source_evidence_archive"
COUNT_FIELDS = {"source_evidence": "entries", "manual_documents": "documents", "events": "events"}
_LENGTHS = struct.Struct(">QQ")
_ENCODER = json.JSONEncoder(sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _json(value):
    return _ENCODER.encode(value).encode("utf-8")


def _encoded_value(value):
    """Emit canonical UTF-8 without allocating a second copy of long source strings."""
    if isinstance(value, str):
        yield b'"'
        for start in range(0, len(value), 4096):
            yield _json(value[start:start + 4096])[1:-1]
        yield b'"'
    elif isinstance(value, (list, tuple)):
        yield b"["
        for index, item in enumerate(value):
            if index:
                yield b","
            yield from _encoded_value(item)
        yield b"]"
    elif isinstance(value, dict):
        yield b"{"
        for index, key in enumerate(sorted(value)):
            if index:
                yield b","
            yield _json(key)
            yield b":"
            yield from _encoded_value(value[key])
        yield b"}"
    else:
        yield _json(value)


def _entry_parts(first, parts):
    _, _, key, expected, _ = first
    size = 0
    for _, offset, entry_key, total, data in chain((first,), parts):
        if offset != size or entry_key != key or total != expected or not data:
            raise ValueError("Broken snapshot source fragment.")
        size += len(data)
        yield bytes(data)
    if size != expected:
        raise ValueError("Incomplete snapshot source evidence.")


def _archived_entries(snapshot, section):
    from django.db.models import Q
    def ordered_rows():
        rows = snapshot.evidence_fragments.filter(section=section).order_by("ordinal", "offset").values_list(
            "ordinal", "offset", "entry_key", "entry_bytes", "data",
        )
        after = Q()
        while page := list(rows.filter(after)[:16]):
            yield from page
            ordinal, offset = page[-1][:2]
            after = Q(ordinal__gt=ordinal) | Q(ordinal=ordinal, offset__gt=offset)

    count = 0
    previous = None
    for ordinal, parts in groupby(ordered_rows(), key=lambda row: row[0]):
        first = next(parts)
        key = first[2]
        if ordinal != count or (section == "source_evidence" and previous is not None and previous >= key):
            raise ValueError("Snapshot source evidence is out of order.")
        yield key, _entry_parts(first, parts)
        count += 1
        previous = key
    field = COUNT_FIELDS[section]
    if count != snapshot.payload[MARKER][field]:
        raise ValueError("Missing snapshot source evidence.")


def _container(entries, section, spool, counts):
    mapping = section == "source_evidence"
    yield b"{" if mapping else b"["
    count = 0
    previous = None
    for key, blocks in entries:
        if mapping and previous is not None and key <= previous:
            raise ValueError("Duplicate or unordered snapshot source key.")
        if section == "manual_documents" and key != str(count):
            raise ValueError("Snapshot document index changed.")
        if count:
            yield b","
        if mapping:
            yield _json(key) + b":"
        if spool is not None:
            key_bytes = key.encode("utf-8")
            start = spool.tell()
            spool.write(_LENGTHS.pack(len(key_bytes), 0))
            spool.write(key_bytes)
        size = 0
        for block in blocks:
            if spool is not None:
                spool.write(block)
            size += len(block)
            yield block
        if spool is not None:
            end = spool.tell()
            spool.seek(start)
            spool.write(_LENGTHS.pack(len(key_bytes), size))
            spool.seek(end)
        count += 1
        previous = key
    counts[section] = count
    yield b"}" if mapping else b"]"


def _encode_fields(mapping, streams, spools, counts, parent=None):
    yield b"{"
    for index, field in enumerate(sorted(mapping)):
        if index:
            yield b","
        yield _json(field) + b":"
        if parent is None and field == "manual_sources" and "manual_documents" in streams:
            yield from _encode_fields(mapping[field], streams, spools, counts, field)
            continue
        section = None
        if parent == "manual_sources" and field == "documents":
            section = "manual_documents"
        elif parent is None and field in ("source_evidence", "events"):
            section = field
        if section in streams:
            yield from _container(streams[section], section, spools.get(section), counts)
        else:
            yield from _encoded_value(mapping[field])
    yield b"}"


def _hash_and_spool(header, streams, spools):
    counts = {}
    digest = hashlib.sha256()
    try:
        for block in _encode_fields(header, streams, spools, counts):
            digest.update(block)
    finally:
        for stream in streams.values():
            stream.close()
    return digest.hexdigest(), counts


def _fragment_rows(snapshot, section, spool, count):
    spool.seek(0)
    for ordinal in range(count):
        key_size, size = _LENGTHS.unpack(spool.read(_LENGTHS.size))
        key = spool.read(key_size).decode("utf-8")
        for offset in range(0, size, FRAGMENT_BYTES):
            data = spool.read(min(FRAGMENT_BYTES, size - offset))
            yield MonthlyEvidenceFragment(snapshot=snapshot, section=section, ordinal=ordinal, offset=offset,
                                         entry_key=key, entry_bytes=size, data=data)


def _stored_streams(snapshot):
    return {section: _archived_entries(snapshot, section) for section, field in COUNT_FIELDS.items()
            if field in snapshot.payload[MARKER]}


def freeze(organization, month, payload, *, receipts=None, documents=None, events=None, base_snapshot=None):
    """Atomically save a snapshot and its evidence. Duplicate logical inputs share a snapshot."""
    from contextlib import ExitStack

    streams = {}
    if base_snapshot is not None and MARKER in base_snapshot.payload:
        streams = _stored_streams(base_snapshot)
    elif receipts is not None:
        streams["source_evidence"] = ((key, _encoded_value(value)) for key, value in receipts)
        if events is not None:
            streams["events"] = ((str(event["id"]), _encoded_value(event)) for event in events)
        if documents is not None:
            streams["manual_documents"] = ((str(index), _encoded_value(doc)) for index, doc in enumerate(documents))
    if not streams:
        payload["hash"] = content_hash(payload)
        return MonthlyEvidenceSnapshot.objects.get_or_create(
            organization=organization, content_hash=payload["hash"], defaults={"month": month, "payload": payload},
        )[0]

    header = {**payload, "source_evidence": {}}
    if "events" in streams:
        header["events"] = []
    if "manual_documents" in streams:
        header["manual_sources"] = {**header["manual_sources"], "documents": []}
    with ExitStack() as files:
        spools = {section: files.enter_context(tempfile.TemporaryFile()) for section in streams}
        digest, counts = _hash_and_spool(header, streams, spools)
        marker = {"version": 1, **{COUNT_FIELDS[section]: count for section, count in counts.items()}}
        with transaction.atomic():
            snapshot, created = MonthlyEvidenceSnapshot.objects.get_or_create(
                organization=organization, content_hash=digest,
                defaults={"month": month, "payload": {**header, MARKER: marker, "hash": digest}},
            )
            if created:
                for section, spool in spools.items():
                    rows = _fragment_rows(snapshot, section, spool, counts[section])
                    while batch := list(islice(rows, 16)):
                        MonthlyEvidenceFragment.objects.bulk_create(batch)
            return snapshot


def logical_events(snapshot):
    if "events" in snapshot.payload.get(MARKER, {}):
        for key, parts in _archived_entries(snapshot, "events"):
            event = json.loads(b"".join(parts))
            if str(event["id"]) != key:
                raise ValueError("Frozen event identity changed.")
            yield event
    else:
        yield from snapshot.payload.get("events", [])


def event_ids(snapshot):
    if "events" in snapshot.payload.get(MARKER, {}):
        rows = snapshot.evidence_fragments.filter(section="events", offset=0).order_by("ordinal")
        return [int(key) for key in rows.values_list("entry_key", flat=True).iterator(chunk_size=1024)]
    return [item["id"] for item in snapshot.payload.get("events", [])]


def logical_documents(snapshot):
    if "documents" in snapshot.payload.get(MARKER, {}):
        for _, parts in _archived_entries(snapshot, "manual_documents"):
            yield json.loads(b"".join(parts))
    else:
        yield from (snapshot.payload.get("manual_sources") or {}).get("documents", [])


def logical_payload(snapshot):
    """Rebuild the original representation for clients requesting the entire snapshot."""
    if MARKER not in snapshot.payload:
        return snapshot.payload
    header = dict(snapshot.payload)
    marker = header.pop(MARKER)
    header["source_evidence"] = {key: json.loads(b"".join(parts))
                                 for key, parts in _archived_entries(snapshot, "source_evidence")}
    if "events" in marker:
        header["events"] = list(logical_events(snapshot))
    if "documents" in marker:
        header["manual_sources"] = {**header["manual_sources"], "documents": list(logical_documents(snapshot))}
    return header


def logical_hash(snapshot):
    """Verify the content identity without retaining the archive in memory."""
    header = {key: val for key, val in snapshot.payload.items() if key not in (MARKER, "hash")}
    if MARKER not in snapshot.payload:
        return content_hash(header)
    return _hash_and_spool(header, _stored_streams(snapshot), {})[0]


def run_receipts(run, inline):
    """Yield canonical key order. A run-scoped completed row supersedes a legacy copy."""
    from heapq import merge
    from startup_updates.receipt_rows import iter_completed_receipts
    pairs = merge(((key, inline[key]) for key in sorted(inline)), iter_completed_receipts(run),
                  key=lambda item: item[0])
    for _, copies in groupby(pairs, key=lambda item: item[0]):
        pair = next(copies)
        for newer in copies:
            pair = newer
        yield pair


def receipt_context(receipts, fallback):
    """Hoist a common legacy context while retaining distinct contexts on their receipts."""
    first = None
    for _, receipt in receipts:
        if "startup_context" in receipt:
            encoded = _json(receipt["startup_context"])
            if first is not None and first != encoded:
                return False, None
            first = encoded
    return True, json.loads(first) if first is not None else fallback


def normalize_receipts(receipts, hoist):
    for key, receipt in receipts:
        if hoist and "startup_context" in receipt:
            receipt = dict(receipt)
            context = receipt.pop("startup_context")
            receipt.setdefault("startup_context_hash", content_hash(context))
        yield key, receipt
