"""Read-only, aggregate-only projection of existing startup security reports."""

import hashlib
import hmac
import json
import time

import requests
from django.conf import settings
from django.db.models import CharField, F
from django.db.models.functions import Cast
from django.db.models.fields.json import KT
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from content_factory.founder_test_orgs import test_organization_ids
from roo.cybertest_models import CybertestCheckout, CybertestCompanyBinding

PAGE_SIZE = 40
COUNT_FIELDS = ("critical", "severe", "high", "medium", "low", "info", "unrated", "pending", "fixed")


class CountsUnavailable(Exception):
    """The scanner did not supply a trustworthy count response."""


def _receipts(offset):
    # Match both sides of the verified binding. Never associate a personal
    # checkout with a startup on the basis of a shared user or repository.
    fixtures = {value.strip().lower() for value in getattr(
        settings, "STARTUP_PORTFOLIO_TEST_COMPANY_IDS", ""
    ).split(",")}
    bindings = CybertestCompanyBinding.objects.filter(
        is_active=True, verified_at__isnull=False, company__closed_at__isnull=True,
    ).exclude(company__organization_id__in=test_organization_ids()).exclude(
        company_id=F("workspace_id"),
    ).annotate(
        subject=Cast("company_id", CharField()), workspace=Cast("workspace_id", CharField()),
    ).exclude(subject__in=fixtures)
    companies = {
        (row["subject"], row["workspace"]): row["company__name"]
        for row in bindings.values("subject", "workspace", "company__name")
    }
    receipts = CybertestCheckout.objects.filter(
        test_mode=False, dispatched_at__isnull=False, audit_id__isnull=False,
    ).annotate(
        subject=KT("binding__mlai_company_id"), workspace=KT("binding__workspace_id"),
        actor=KT("binding__github_actor_id"),
    ).filter(workspace__in=[key[1] for key in companies]).order_by(
        "dispatched_at", "id"
    ).values("id", "audit_id", "actor", "subject", "workspace")[offset:offset + PAGE_SIZE + 1]
    page = list(receipts)
    requests_by_id = {}
    startups = {}
    for row in page[:PAGE_SIZE]:
        pair = (row["subject"], row["workspace"])
        if pair not in companies:
            continue
        audit = str(row["audit_id"])
        requests_by_id[audit] = {
            "actor": row["actor"], "workspaceId": row["workspace"],
            "auditId": audit, "checkoutId": str(row["id"]),
        }
        startups[audit] = {"startupId": row["subject"], "startup": companies[pair]}
    return requests_by_id, startups, len(page) > PAGE_SIZE


def _read_counts(receipts):
    key = settings.CYBERTEST_BILLING_API_KEY
    if (not settings.CYBERTEST_ENTRY_PRODUCTION_ENABLED
            or settings.CYBERTEST_APP_ORIGIN != "https://chat.mlai.au"
            or settings.CYBERTEST_BASE_PATH != "/cybertest" or len(key) < 32):
        raise CountsUnavailable
    body = json.dumps(list(receipts), separators=(",", ":")).encode()
    timestamp = str(int(time.time()))
    signature = hmac.new(key.encode(), b"mlai-scan-counts-v1\n" + timestamp.encode() + b"\n" + body,
                         hashlib.sha256).hexdigest()
    try:
        with requests.post(
            "https://chat.mlai.au/cybertest/internal/scan-counts", data=body,
            headers={"Content-Type": "application/json", "X-MLAI-Time": timestamp, "X-MLAI-Signature": signature},
            timeout=(3, 15), allow_redirects=False, stream=True,
        ) as response:
            if response.status_code != 200:
                raise CountsUnavailable
            data = bytearray()
            for chunk in response.iter_content(8192):
                data.extend(chunk)
                if len(data) > 32768:
                    raise CountsUnavailable
            return json.loads(data)["scans"]
    except (requests.RequestException, KeyError, TypeError, ValueError):
        raise CountsUnavailable from None


def scan_page(offset):
    """Allow only names, startup IDs, scan dates and counts through to staff."""
    receipts, startups, more = _receipts(offset)
    scans = []
    rows = _read_counts(receipts.values()) if receipts else []
    if not isinstance(rows, list):
        raise CountsUnavailable
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            raise CountsUnavailable
        startup = startups.pop(row["id"], None)
        if startup is None or not isinstance(row.get("scannedAt"), str):
            raise CountsUnavailable
        try:
            scanned_at = parse_datetime(row["scannedAt"])
        except (ValueError, OverflowError):
            raise CountsUnavailable from None
        if not scanned_at or timezone.is_naive(scanned_at):
            raise CountsUnavailable
        scan = {**startup, "scannedAt": scanned_at.isoformat()}
        for field in COUNT_FIELDS:
            count = row.get(field)
            if field == "severe" and field in row and count is None:
                scan[field] = None
            elif type(count) is int and 0 <= count <= 2147483647:
                scan[field] = count
            else:
                raise CountsUnavailable
        scans.append(scan)
    return {"scans": scans, "next": offset + PAGE_SIZE if more else None}
