"""What the founder-health report says about the articles of a week."""
from math import ceil

REVIEW_STATUSES = frozenset({"completed", "needs_review", "awaiting_approval", "approval_required", "ready_for_review", "review_ready", "pr_opened", "publish_bundle_ready"})


def _percentile(values, fraction):
    ordered = sorted(values)
    return round(ordered[max(0, ceil(len(ordered) * fraction) - 1)], 3) if ordered else None


def article_request_groups(rows):
    """Group the runs of one paid request; a run without a recorded spend stands for itself."""
    groups = {}
    for index, row in enumerate(rows):
        request = row.get("run_request") if isinstance(row.get("run_request"), dict) else {}
        spend = str(request.get("roo_points_ledger_id") or "")
        paid = len(spend) <= 19 and spend.isdecimal() and int(spend) > 0
        key = ("spend", spend) if paid else ("run", row.get("run_id") or f"sample:{index}")
        groups.setdefault((row.get("organization_id"), *key), []).append(row)
    return groups.values()


def _article_roots(rows):
    roots = []
    for group in article_request_groups(rows):
        reviews = [row for row in group if row.get("status") in REVIEW_STATUSES]
        selected = max(reviews or group, key=lambda row: row.get("updated_at").isoformat() if row.get("updated_at") else "")
        results = [row.get("result") if isinstance(row.get("result"), dict) else {} for row in group]
        calls = [value["content_acceptance_calls"] for value in results if type(value.get("content_acceptance_calls")) is int and value["content_acceptance_calls"] >= 0]
        starts = [row["created_at"] for row in group if row.get("created_at")]
        result = {**(selected.get("result") or {}),
            "reconciliation_recovery": any(value.get("reconciliation_recovery") or (value.get("reconciliation") or {}).get("outcome") in {
                "adopted_remote_terminal", "worker_recovery_exhausted", "missing_on_remote", "placeholder_never_dispatched"} for value in results)}
        if calls:
            result["content_acceptance_calls"] = sum(calls)
        roots.append({**selected, "created_at": min(starts) if starts else None, "result": result})
    return roots


def summarize_articles(article_rows):
    """Keep missing instrumentation visible instead of reporting invented success."""
    attempts = len(article_rows)
    article_rows = _article_roots(article_rows)
    durations, review_calls = [], []
    ready, repairs = 0, 0
    for row in article_rows:
        result = row.get("result") if isinstance(row.get("result"), dict) else {}
        if row.get("status") in REVIEW_STATUSES:
            ready += 1
            start, end = row.get("created_at"), row.get("updated_at")
            if start and end and end >= start:
                durations.append((end - start).total_seconds())
        calls = result.get("content_acceptance_calls")
        if isinstance(calls, int) and not isinstance(calls, bool) and calls >= 0:
            review_calls.append(calls)
        repair = result.get("reconciliation") or {}
        repairs += int(bool(result.get("reconciliation_recovery")) or repair.get("outcome") in {
            "adopted_remote_terminal", "worker_recovery_exhausted", "missing_on_remote", "placeholder_never_dispatched"})
    return {"articleRuns": len(article_rows), "articleAttempts": attempts, "articlesReachingReview": ready,
        "sweepRepairs": repairs,
        "durationSeconds": {"p50": _percentile(durations, .5), "p90": _percentile(durations, .9),
            "sample": len(durations), "method": "creation_to_terminal_observation"},
        "reviewCalls": {"mean": round(sum(review_calls) / len(review_calls), 3) if review_calls else None,
            "p50": _percentile(review_calls, .5), "p90": _percentile(review_calls, .9), "sample": len(review_calls)}}
