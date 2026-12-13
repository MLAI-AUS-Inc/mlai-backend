"""Read-only, project-specific projection of Roo's reviewed Studio work ledger.

All arithmetic stays in millionths of an hour. Neither money, task sizes nor
issue estimates are a source of time. The client never receives a source ID,
evidence, a supplier identity, an invoice number or a finance record.
"""
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from ..studio_report_source import TZ, instant
from .binding import decoded, hex_id, private_file, require, uuid

DAY = timedelta(days=1)
MAX_UNITS = 2**53 - 1


def day(value):
    result = date.fromisoformat(value)
    require(result.isoformat() == value)
    return result


def _quantity(value, *, positive=False):
    require(type(value) is int and int(positive) <= value <= MAX_UNITS)
    return value


def _text(value, limit=8192):
    require(isinstance(value, str) and value.strip() and len(value) <= limit)
    return value


def _records(rows, evidence):
    require(isinstance(rows, list))
    result = {}
    for row in rows:
        key = _text(row["id"], 200)
        refs = row["evidence_ids"]
        require(key not in result and isinstance(refs, list) and refs and len(set(refs)) == len(refs))
        for ref in refs:
            _text(evidence[ref]["reference"])
            hex_id(evidence[ref]["sha256"])
        result[key] = row
    return result


def source_binding(path, team, project):
    """Resolve one reviewed project binding, never by title, ticket text, name or email."""
    sources = decoded(private_file(Path(path), 2 * 1024 * 1024))
    matches = []
    for owner, source in sources.items():
        chat = source.get("chat_projects")
        if chat is None:
            continue
        for original, mapping in chat["projects"].items():
            if mapping["team"] == team and mapping["project"] == project:
                require(uuid(original) in source["project_ids"] and not source.get("contract_cash"))
                require(chat["workspace"] == source["team"] and chat["organization"] == source["linear_organization"])
                require(isinstance(mapping["readers"], list))
                readers = {uuid(key) for key in mapping["readers"]}
                require(len(readers) == len(mapping["readers"]))
                matches.append((owner, source, original, hex_id(chat["relay"]), readers))
    require(len(matches) == 1)
    return matches[0]


def load_work(source):
    """Load only the operator-owned work manifest, with no provider reads or refresh side effects."""
    return decoded(private_file(Path(source["work_manifest"]), 32 * 1024 * 1024))


def _checked_work(manifest, source, owner, now):
    snapshot = manifest["snapshot"]
    require(snapshot["version"] == 1 and snapshot["team"] == source["team"]
            and snapshot["organization"] == source["linear_organization"]
            and set(snapshot["clients"]) == {owner})
    data = snapshot["clients"][owner]
    require(data["hours_reporting"] is True and isinstance(data["project_ids"], list)
            and len(set(data["project_ids"])) == len(data["project_ids"])
            and sorted(data["project_ids"]) == sorted(source["project_ids"]))
    reviewed = instant(manifest["reviewed_at"])
    complete = instant(manifest["hours_complete_through"])
    first, last = day(data["coverage"]["start"]), day(data["coverage"]["through"])
    require(complete <= reviewed <= now and first <= last <= instant(data["as_of"]).astimezone(TZ).date()
            and last <= now.astimezone(TZ).date() and (last - first).days <= 36600)
    evidence = snapshot["evidence"]
    invoices = _records(data["contractor_invoices"], evidence)
    rows = _records(data["hours"], evidence)
    pending = _records(data.get("pending_work", []), evidence)
    allocated = defaultdict(int)
    for row in rows.values():
        require(row["project_id"] in data["project_ids"])
        _text(row["description"])
        _text(row["builder_id"], 200)
        _text(row["allocation_note"])
        quantity = _quantity(row["hour_units"], positive=True)
        start, end = day(row["work_start"]), day(row["work_end"])
        require(first <= start <= end <= last)
        if "work_start_at" in row or "work_end_at" in row:
            a, b = instant(row["work_start_at"]), instant(row["work_end_at"])
            require(a < b and a.astimezone(TZ).date() == start and b.astimezone(TZ).date() == end)
        require(row.get("submission_source") in {None, "invoice", "linear"})
        require(row.get("submission_source") or end <= complete.astimezone(TZ).date())
        invoice = row.get("invoice_id")
        if invoice is not None:
            require(invoice in invoices)
            allocated[invoice] += quantity
        require(row["date_basis"] in {"work_dates", "estimated_work_period", "invoice_date"})
        if row["date_basis"] == "invoice_date":
            require(invoice is not None and start == end == day(invoices[invoice]["date"]))

    # Conserve the whole invoice before filtering a project or date range. A
    # multi-project invoice must never be attributed in full to every client.
    identities = set()
    unresolved = bool(pending)
    for key, row in invoices.items():
        identity = (_text(row["supplier"], 200), _text(row["number"], 200))
        require(identity not in identities and first <= day(row["date"]) <= last)
        identities.add(identity)
        excluded = _quantity(row["excluded_hour_units"])
        unknown = _quantity(row["unresolved_hour_units"])
        if excluded or unknown:
            _text(row["allocation_note"])
        unresolved |= bool(unknown)
        require(allocated[key] + excluded + unknown == _quantity(row["hour_units"], positive=True))
    return data, rows, first, last, reviewed, complete, unresolved


def _portion(units, first, last, start, end):
    """Roo allocates remainder microhours to the earliest calendar days."""
    per_day, remainder = divmod(units, (last - first).days + 1)
    offset = (start - first).days
    length = (end - start).days + 1
    return length * per_day + min(length, max(0, remainder - offset))


def project_hours(manifest, source, owner, original, *, start=None, end=None, breakdown=False, now=None):
    """Check the ledger and project an inclusive range with separately labelled submitted work."""
    data, rows, first, last, reviewed, complete, unresolved = _checked_work(
        manifest, source, owner, now or datetime.now(timezone.utc)
    )
    require(original in data["project_ids"] and (start is None) == (end is None))
    requested_start, requested_end = start or first, end or last
    require(requested_start <= requested_end)
    start, end = max(first, requested_start), min(last, requested_end)
    # A partial-day reviewer timestamp cannot attest to the rest of that day.
    certified = min(last, complete.astimezone(TZ).date() - DAY)
    gaps = []
    if start > end or start != requested_start or requested_end > certified:
        gaps.append("coverage")
    if unresolved or any(row["project_id"] == original for row in data.get("qualifications", [])):
        gaps.append("allocation")

    daily = (requested_end - requested_start).days < 32
    totals = {"reviewed": 0, "matched": 0, "submitted": 0}
    periods = defaultdict(lambda: {"reviewed": 0, "submitted": 0})
    builders = defaultdict(lambda: {"reviewed": 0, "submitted": 0})
    details = []
    names = source.get("chat_projects", {}).get("contributors", {})
    work = sorted((r for r in rows.values() if r["project_id"] == original),
                  key=lambda r: (r["work_start"], r["work_end"], r["id"]))
    keys = sorted({row["builder_id"] for row in work})
    labels = {key: _text(names.get(key, f"Contributor {index}"), 100)
              for index, key in enumerate(keys, 1)}
    require(len(set(labels.values())) == len(labels))
    estimated = False
    for row in work:
        a, b = day(row["work_start"]), day(row["work_end"])
        left, right = max(a, start), min(b, end)
        if left > right:
            continue
        units = _portion(row["hour_units"], a, b, left, right)
        if not units:
            continue
        kind = "submitted" if row.get("submission_source") else "reviewed"
        matched = kind == "reviewed" and row.get("invoice_id") is not None
        contributor = labels[row["builder_id"]]
        builders[contributor][kind] += units
        totals[kind] += units
        totals["matched"] += units if matched else 0
        split = a != b or row["date_basis"] != "work_dates"
        estimated |= split
        cursor = left
        while cursor <= right:
            label = cursor.isoformat() if daily else cursor.isoformat()[:7]
            boundary = cursor if daily else min(right, (cursor.replace(day=28) + DAY * 4).replace(day=1) - DAY)
            periods[label][kind] += _portion(row["hour_units"], a, b, cursor, boundary)
            cursor = boundary + DAY
        if breakdown:
            details.append({
                "contributor": contributor, "description": row["description"],
                "start": left.isoformat(), "end": right.isoformat(), "units": units,
                "source": "invoice" if matched else kind, "estimated": split,
            })

    for kind in ("reviewed", "submitted"):
        require(sum(row[kind] for row in periods.values()) == _quantity(totals[kind]))
    if totals["submitted"]:
        gaps.append("submissions")
    if not (totals["reviewed"] or totals["submitted"]) and gaps:
        return {"status": "unavailable", "gaps": gaps, "complete_through": complete.isoformat()}
    return {
        "status": "partial" if gaps else "complete", "gaps": gaps,
        "start": start.isoformat(), "end": end.isoformat(),
        "reviewed_at": reviewed.isoformat(), "complete_through": complete.isoformat(),
        "estimated": estimated, "totals": totals, "periods": [
            {"label": name, **periods[name]} for name in sorted(periods)
        ], "contributors": [{"label": name, **values} for name, values in sorted(builders.items())],
        "entries": details,
    }
