"""One authorised, time-bounded LinkedIn Page reshare of a scheduled Chat post."""

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import sleep
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.utils.crypto import constant_time_compare

from community_chat import socials
from community_chat.admin_access import AdminError, require_mlai_admin
from community_chat.socials_zernio import ZernioError

logger = logging.getLogger(__name__)
WINDOW = timedelta(minutes=10)
POLL_SECONDS = 12


def _now():
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class Plan:
    actor_id: int
    post_id: str
    member_id: str
    page_id: str
    scheduled: datetime

    def check_window(self):
        if not self.scheduled <= _now() < self.scheduled + WINDOW:
            raise CommandError("Outside the 10-minute reshare window. Check both queues.")

    def grants(self):
        user = get_user_model().objects.filter(pk=self.actor_id, is_active=True).first()
        if user is None:
            raise AdminError()
        require_mlai_admin(user)
        grants = socials.destinations_for(user)
        member, page = grants.get(self.member_id), grants.get(self.page_id)
        if not (member and page and member.can_publish and page.can_publish
                and member.platform == page.platform == "linkedin"
                and member.owner == str(user.community_chat_profile_id) and not member.organization_urn
                and page.owner == "mlai" and page.organization_urn and member.profile != page.profile):
            raise AdminError()
        return member, page

    def marker(self, page):
        # The same request must keep the same provider idempotency key even if retried.
        request_id = uuid5(NAMESPACE_URL, f"mlai:linkedin:reshare:{self.member_id}:{self.post_id}:{page.id}")
        return page.marker(str(request_id))

    def source(self, member, page, client):
        post = client.get_post(self.post_id)
        row = _checked_post(member, post, self.post_id)
        leg = post["platforms"][0]
        options = leg.get("platformOptions") or {}
        if (socials._instant(post["scheduledFor"]) != self.scheduled
                or socials._instant(row["scheduled_for"]) != self.scheduled
                or post.get("visibility") not in (None, "public") or options.get("reshareUrl")
                or row["status"] not in ("scheduled", "publishing", "published")
                or socials._media(post) is None or not (row["content"] or socials._media(post))):
            raise CommandError("Source is not the expected scheduled original.")
        # Include the exact actor and both destinations, never the status, timestamps
        # or provider-generated media dimensions that change during publication.
        media = leg.get("customMedia") or post.get("mediaItems") or []
        digest = socials._sign(
            "linkedin-reshare-v1", self.actor_id, post["id"], post["externalId"], self.marker(page),
            member.username, page.username, socials._iso(self.scheduled), leg["id"],
            post.get("visibility"), post.get("title"), post.get("content"), leg.get("customContent"), options,
            [{k: item.get(k) for k in ("type", "url", "title", "altText", "thumbnail", "subtitles")}
             for item in media],
        )
        return digest, row["status"], leg


def _checked_post(grant, post, post_id):
    row = socials._snapshot(grant, post)
    leg = post["platforms"][0]
    if (row["id"] != post_id or post.get("warnings") or post.get("fromQueue") or post.get("contentNotRetained")
            or post.get("recycledFromPostId") or (post.get("recycling") or {}).get("enabled")
            or leg.get("removedFromPlatformAt") or leg.get("hold") or leg.get("deferral") or leg.get("error")):
        raise CommandError("Unexpected Socials post. Check both queues.")
    return row


def _wait_for_publication(client, post_id, plan, grant):
    job_id = "job_post_" + socials._identifier(post_id)
    use_jobs = True
    for _ in range(int(WINDOW.total_seconds() / POLL_SECONDS)):
        plan.check_window()
        if use_jobs:
            try:
                job = client._request("GET", f"/jobs/{job_id}", expected_id=job_id)
            except ZernioError as exc:
                # A profile key scoped to publishing may not have access to Jobs.
                if exc.code not in ("unauthorized", "not_found"):
                    raise
                use_jobs = False
        if use_jobs:
            if job.get("type") != "post_publish":
                raise CommandError("Unexpected job type.")
            if job.get("status") == "succeeded" and (job.get("result") or {}).get("postId") == post_id:
                return
            pending = job.get("status") in ("queued", "running")
        else:
            status = _checked_post(grant, client.get_post(post_id), post_id)["status"]
            if status == "published":
                return
            pending = status in ("scheduled", "publishing")
        if not pending:
            raise CommandError("Publication failed or unverified. Check both queues.")
        sleep(POLL_SECONDS)
    raise CommandError("Publication timed out. Check both queues.")


def _reference(leg, page):
    # Prefer the exact share/UGC URN. Activity URNs are accepted only as a post link.
    post_id = leg["platformPostId"]
    if isinstance(post_id, str) and re.fullmatch(r"urn:li:(?:share|ugcPost):[0-9]+", post_id):
        return post_id
    reference = socials._reshare(leg.get("platformPostUrl"), page)
    if urlsplit(reference).hostname not in ("www.linkedin.com", "linkedin.com"):
        raise CommandError("No verified LinkedIn post link.")
    return reference


def _create_once(plan, page, client, reference):
    marker = plan.marker(page)
    matches = client.find_posts(page.id, marker)
    if not matches:
        target = {"platform": "linkedin", "accountId": page.id,
                  "platformOptions": {"organizationUrn": page.organization_urn, "reshareUrl": reference}}
        socials.check_day(page, client, _now())
        plan.check_window()
        try:
            result = client._request("POST", "/posts", key=marker, body={
                "platforms": [target], "publishNow": True, "externalId": marker,
                "timezone": "Australia/Melbourne",
            })
        except ZernioError:
            # Never issue a second POST on an uncertain response.
            matches = client.find_posts(page.id, marker)
        else:
            if result.get("warnings"):
                raise CommandError("Page job returned warnings. Check both queues.")
            return socials._identifier(result.get("id"))
    if len(matches) != 1 or matches[0].get("externalId") != marker:
        raise CommandError("Ambiguous Page job. Check both queues before any retry.")
    return socials._identifier(matches[0].get("id"))


def _verify_page(plan, page, client, reference, post_id):
    post = client.get_post(post_id)
    row = _checked_post(page, post, post_id)
    if (post.get("externalId") != plan.marker(page) or row.get("reshare_url") != reference
            or row["content"] or socials._media(post) != ()
            or (post["platforms"][0].get("platformOptions") or {}).get("firstComment")):
        raise CommandError("Page job does not match the requested reshare.")
    return row["status"]


def _run(plan, dry_run, expected):
    if dry_run:
        if expected or _now() >= plan.scheduled:
            raise CommandError("Prepare without a digest before the scheduled time.")
    else:
        if not re.fullmatch(r"[0-9a-f]{64}", expected or ""):
            raise CommandError("Supply the original dry-run digest with --publish.")
        plan.check_window()
    member, page = plan.grants()
    personal = member.client()
    digest, status, _ = plan.source(member, page, personal)
    if dry_run:
        company = page.client()
        if status != "scheduled" or company.find_posts(page.id, plan.marker(page)):
            raise CommandError("Source must be scheduled and have no existing Page job.")
        socials.check_day(page, company, plan.scheduled)
        return {"status": "prepared", "digest": digest, "scheduled_for": socials._iso(plan.scheduled)}
    if not constant_time_compare(expected, digest):
        raise CommandError("Source or permissions changed after preparation.")
    if status != "published":
        _wait_for_publication(personal, plan.post_id, plan, member)

    # Waiting can outlive the original authorisation or connection. Check both again.
    plan.check_window()
    member, page = plan.grants()
    company = page.client()
    digest, status, leg = plan.source(member, page, member.client())
    if (status != "published" or not constant_time_compare(expected, digest)
            or not plan.scheduled <= socials._instant(leg.get("publishedAt")) < plan.scheduled + WINDOW):
        raise CommandError("Original publication was not verified in the delivery window.")
    reference = _reference(leg, page)
    with socials.day_claim(page, _now()):
        post_id = _create_once(plan, page, company, reference)
        status = _verify_page(plan, page, company, reference, post_id)
    if status in ("publishing", "scheduled"):
        _wait_for_publication(company, post_id, plan, page)
        status = _verify_page(plan, page, company, reference, post_id)
    if status != "published":
        raise CommandError("Page publication unverified. Check both queues.")
    return {"status": "published", "post_id": post_id}


class Command(BaseCommand):
    help = "Prepare or publish one verified LinkedIn Page reshare of a personal Socials post."

    def add_arguments(self, parser):
        parser.allow_abbrev = False
        parser.add_argument("--actor-id", type=int, required=True)
        parser.add_argument("--post-id", required=True)
        parser.add_argument("--member-account-id", required=True)
        parser.add_argument("--page-account-id", required=True)
        parser.add_argument("--scheduled-for", required=True)
        operation = parser.add_mutually_exclusive_group(required=True)
        operation.add_argument("--dry-run", action="store_true")
        operation.add_argument("--publish", action="store_true")
        parser.add_argument("--digest")

    def handle(self, *args, **options):
        outcome = "unverified"
        try:
            if options["dry_run"] == options["publish"]:
                raise CommandError("Choose --dry-run or --publish.")
            plan = Plan(options["actor_id"], socials._identifier(options["post_id"]),
                        socials._identifier(options["member_account_id"]),
                        socials._identifier(options["page_account_id"]),
                        socials._instant(options["scheduled_for"]))
            result = _run(plan, options["dry_run"], options["digest"])
            outcome = result["status"]
            return json.dumps(result, sort_keys=True)
        except AdminError:
            raise CommandError("Actor lacks current publishing access to both accounts.") from None
        except (socials.CalendarError, ZernioError, ValueError, AttributeError, KeyError, TypeError):
            raise CommandError("Could not verify the Socials jobs. Inspect both queues before any retry.") from None
        finally:
            logger.info("socials.reshare actor=%s publish=%s outcome=%s",
                        options["actor_id"], options["publish"], outcome)
