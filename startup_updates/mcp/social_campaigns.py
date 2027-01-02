"""Short-lived, grant-bound Socials approvals. Zernio remains the only job queue."""

import base64
import re
import secrets
from contextlib import ExitStack
from io import BytesIO
from uuid import UUID

from django.core.cache import cache
from PIL import Image
from rest_framework.exceptions import PermissionDenied, ValidationError

from community_chat import socials as calendar, socials_ingest as ingest
from community_chat.socials_zernio import ZernioError

from . import social_files, socials
from .private_article_text import shareable

PREVIEW_SECONDS = 15 * 60
# Keep a small hash/tombstone through the full scheduling horizon, never file bytes or signed URLs.
CLAIM_SECONDS = 181 * 86400
_LINKEDIN = re.compile(r"@\[(https://www\.linkedin\.com/(in|company)/[A-Za-z0-9_-]+/?)\]")


def _scope(principal):
    return calendar._sign("social-campaign", principal.grant["id"], principal.grant["resource"],
                          str(principal.user.pk), str(principal.session.pk))


def _account(accounts, value):
    if not isinstance(value, str) or value not in accounts:
        raise PermissionDenied("Choose a Socials account authorised for this connection.")
    return accounts[value]


def _identity(account):
    return {"accountId": account.id, "platform": account.platform, "label": account.label,
            "username": account.username, "owner": "mlai" if account.owner == "mlai" else "personal"}


def _media_field(info):
    return "video_url" if info["mimeType"].startswith("video/") else "image_url"


def _duration(data, account, info):
    if account.platform == "youtube" and info["durationSeconds"] > 900:
        client = account.client()
        if client.get_account(account.id).get("youtubeLongUploadsStatus") != "allowed":
            raise ValidationError("Verify YouTube long-upload access for this channel before scheduling over 15 minutes.")
    if account.platform == "tiktok" and info["durationSeconds"] is not None:
        if "duration_seconds" in data and (type(data["duration_seconds"]) not in (float, int)
                                          or data["duration_seconds"] != info["durationSeconds"]):
            raise ValidationError("Use the inspected video duration or omit durationSeconds.")
        data["duration_seconds"] = info["durationSeconds"]


def apply_upload(principal, account, data, ref):
    """Resolve a completed upload without revealing its public URL to an MCP client."""
    if principal.grant.get("socialCampaigns") is not True:
        raise PermissionDenied("Reconnect to use Socials uploads.")
    record = ingest.resolve(principal.user, account, _scope(principal), ref)
    info = record["media"]
    data[_media_field(info)] = record["url"]
    _duration(data, account, info)
    return info


def _mentions(client, account, data):
    # Resolve before approval so the reviewed name and URN are also the exact write and readback.
    found = []

    def lookup(match):
        if len(found) == 10:
            raise ValidationError("Use at most ten LinkedIn mentions per destination.")
        url = match[1]
        kind = "person" if match[2] == "in" else "organization"
        result = client.linkedin_mention(account.id, url)
        urn, name = result.get("urn"), result.get("displayName")
        if (result.get("platform") != "linkedin" or result.get("type") != kind
                or not isinstance(urn, str) or not re.fullmatch(rf"urn:li:{kind}:[A-Za-z0-9_-]+", urn)
                or not shareable(name) or not name.strip() or len(name) > 255
                or any(ch in name for ch in "[]\r\n") or result.get("warning")
                or result.get("mentionFormat") != f"@[{name}]({urn})"):
            raise ValidationError("Check the supplied LinkedIn identity before scheduling.")
        found.append({"profile": url, "name": name, "urn": urn})
        return result["mentionFormat"]

    for field in ("content", "first_comment"):
        if field in data and "@[" in data[field]:
            if account.platform != "linkedin" or "@[" in _LINKEDIN.sub("", data[field]):
                raise ValidationError("Use only confirmed LinkedIn profile or company URLs inside @[...].")
            data[field] = _LINKEDIN.sub(lookup, data[field])
    return found


def _tiktok(client, account, data):
    video = "video_url" in data
    name, audiences, maximum = client.creator_limits(account.id, video=video)
    if not shareable(name):
        raise calendar.CalendarError("unavailable")
    if video and data["duration_seconds"] > maximum:
        raise ValidationError("This clip exceeds the creator's current duration limit.")
    if data["audience"] not in audiences:
        raise ValidationError("Choose an available TikTok audience from the live calendar.")
    return {"creatorNickname": name, "audience": data["audience"], "availableAudiences": audiences,
            "ownBrand": data["own_brand"], "disclosure": "Promotional content" if data["own_brand"] else "None",
            "comments": False, "duet": False, "stitch": False,
            **({"durationSeconds": data["duration_seconds"], "maxVideoSeconds": maximum} if video else
               {"description": data.get("photo_description", data["content"]).strip(),
                "autoAddMusic": False, "fallbackMusic": "If music is required Zernio may add a trending commercial track."}),
            "consentRequired": "Creator must view the media, choose privacy and disclosure, review the text and "
                               "approve publication and music rights. By posting, you agree to TikTok’s Music Usage "
                               "Confirmation. No paid partnerships or AI-generated clips. Processing may take minutes.",
            "musicTerms": "https://www.tiktok.com/legal/page/global/music-usage-confirmation/en"}


def _thumbnail(media):
    with Image.open(media.file) as image:
        image.thumbnail((400, 400))
        output = BytesIO()
        image.convert("RGBA").save(output, format="PNG")
    return {"type": "image", "mimeType": "image/png", "data": base64.b64encode(output.getvalue()).decode()}


def _row(principal, accounts, item, campaign, sources, thumbnails):
    account = accounts[item["accountId"]]
    identity = account.selection_id(principal.user)
    request_id = str(UUID(calendar._sign("campaign-row", campaign, identity)[:32], version=4))
    data = {key: item[k] for k, key in socials._FIELDS.items() if k in item}
    data["request_id"] = request_id
    automatic = data.get("scheduled_for") == "next_available"
    emergency = data.get("emergency", False)
    if automatic and emergency:
        raise ValidationError("Choose an exact publication time for an explicitly authorised emergency.")
    info = None
    if "fileIndex" in item:
        source = sources[item["fileIndex"]]
        media = source.inspect(account)
        info = ingest.describe(media)
        _duration(data, account, info)
        # Stand-in for local validation only. It is removed before saving the plan.
        data[_media_field(info)] = "https://example.org/file." + ingest.extension(media.mime)
        if media.mime.startswith("image/") and media.sha256 not in thumbnails:
            thumbnails[media.sha256] = _thumbnail(media)
    elif "mediaRef" in item:
        ref = item["mediaRef"]
        if isinstance(ref, str) and ref.startswith("up_"):
            info = apply_upload(principal, account, data, ref)
        else:
            data.update(calendar.reuse_media(accounts, ref))
    client = account.client()
    if automatic:
        # Only the concrete instant enters the approved plan. A conflict at
        # write time must fail the row instead of moving it to another day.
        data["scheduled_for"] = calendar._iso(calendar.next_slot(account, client=client))
    mentions = _mentions(client, account, data)
    target, content, media_pair, options, marker = calendar.prepare(account, data, preview=True)
    if not automatic and not emergency:
        calendar.check_day(account, client, target, marker=marker)
    review = {**_identity(account), "content": content, "scheduledFor": calendar._iso(target),
              "melbourneTime": target.astimezone(calendar.MELBOURNE).isoformat(), "emergency": emergency}
    if mentions:
        review["linkedinMentions"] = mentions
    if account.platform == "youtube" and info and info["durationSeconds"] > 900:
        review["requiresLongUploadAccess"] = True
    if account.platform == "tiktok":
        review["tiktok"] = _tiktok(client, account, data)
    else:
        review["options"] = options
    if media_pair:
        kind, url = media_pair
        review["media"] = {"type": kind, **(info or {})}
        if "fileIndex" in item:
            del data[_media_field(info)]
            review["media"].update(fileIndex=item["fileIndex"], sourceSha256=source.digest,
                                   publicUpload=True)
            if kind == "image":
                review["media"]["previewNumber"] = list(thumbnails).index(info["sha256"]) + 1
        else:
            if not shareable(url):
                raise ValidationError("Use a public, unsigned attachment.")
            review["media"]["source"] = "mediaRef" if "mediaRef" in item else "public URL"
            review["media"]["reference"] = item.get("mediaRef", calendar._sign(url))
            if "mediaRef" not in item:
                review["media"]["host"] = calendar._https(url).hostname
    return {"identity": identity, "data": data, "review": review, "file": item.get("fileIndex"),
            "info": info, "ref": item.get("mediaRef")}


def _preview(principal, args, accounts, stack, recheck):
    posts = args.get("posts")
    campaign = calendar._uuid(args.get("campaignId"))
    if args.keys() - {"campaignId", "files", "posts"} or not isinstance(posts, list) or not 1 <= len(posts) <= 12:
        raise ValidationError("Specify one to twelve exact destinations.")
    used, ids = set(), set()
    for item in posts:
        if not isinstance(item, dict) or item.keys() - socials._ROW.keys():
            raise ValidationError("Check the campaign fields. Approval is a separate step.")
        account = _account(accounts, item.get("accountId"))
        if account.id in ids or len(item.keys() & {"fileIndex", "imageUrl", "videoUrl", "mediaRef", "reshareUrl"}) > 1:
            raise ValidationError("Use each account once with at most one media source.")
        ids.add(account.id)
        socials._check_text(item)
        if "fileIndex" in item:
            if type(item["fileIndex"]) is not int:
                raise ValidationError("Use a zero-based file index.")
            used.add(item["fileIndex"])
    sources = social_files.download(stack, args.get("files", []), used)
    thumbnails = {}
    rows = []
    for index, item in enumerate(posts, start=1):
        try:
            rows.append(_row(principal, accounts, item, campaign, sources, thumbnails))
        except calendar.CalendarError as exc:
            if exc.code != "invalid":
                raise
            raise ValidationError(f"Row {index}: check the caption, time, media and platform options.") from None
    recheck()
    preview_id = secrets.token_hex(32)
    plan = {"campaign": campaign, "scope": _scope(principal), "rows": rows,
            "files": [s.digest for s in sources]}
    if not cache.add("social-preview:" + preview_id, plan, timeout=PREVIEW_SECONDS):
        raise calendar.CalendarError("unavailable")
    return {"previewId": preview_id, "campaignId": campaign, "expiresInSeconds": PREVIEW_SECONDS,
            "posts": [r["review"] for r in rows], "scheduled": False,
            "approval": "Review every destination, caption, attachment, time and option. View the original video "
                        "in the host. Edit by preparing a new preview."
                        + (" Explicitly approve each emergency override." if any(r["review"]["emergency"] for r in rows) else "")
                        + (" Attached files will be public on Zernio." if sources else ""),
            "_images": list(thumbnails.values())}


def _check_ref(principal, accounts, row):
    if row["ref"]:
        check = {}
        if row["ref"].startswith("up_"):
            apply_upload(principal, accounts[row["data"]["account_id"]], check, row["ref"])
        else:
            check = calendar.reuse_media(accounts, row["ref"])
        if any(row["data"].get(k) != v for k, v in check.items()):
            raise calendar.CalendarError("conflict")


def _schedule(principal, args, accounts, stack, recheck):
    token = args.get("previewId")
    if (args.keys() - {"confirmed", "previewId", "files", "tiktokConsents"}
            or not isinstance(token, str) or not re.fullmatch("[0-9a-f]{64}", token)):
        raise ValidationError("Use the approved preview without edits.")
    plan = cache.get("social-preview:" + token)
    if not plan or plan["scope"] != _scope(principal):
        raise ValidationError("This preview is unavailable. Review a fresh preview on this connection.")
    rows = plan["rows"]
    required = {r["review"]["accountId"] for r in rows if "tiktok" in r["review"]}
    consents = args.get("tiktokConsents", [])
    if (not isinstance(consents, list) or not all(isinstance(c, str) for c in consents)
            or len(consents) != len(required) or set(consents) != required):
        raise ValidationError("Require explicit creator consent for each exact TikTok preview and music terms.")
    for row in rows:
        account = _account(accounts, row["data"]["account_id"])
        if account.selection_id(principal.user) != row["identity"]:
            raise PermissionDenied("A reviewed account has changed.")
    sources = social_files.download(stack, args.get("files", []), set(range(len(plan["files"]))))
    if [s.digest for s in sources] != plan["files"]:
        raise ValidationError("Attachments differ from the approved preview. Review them again.")

    def check_approval():
        if not cache.get("social-preview:" + token):
            raise ValidationError("Preview expired. Check the calendar before reviewing again.")
        recheck()

    # Different previews of an unsent draft are fine. The first approved payload freezes its UUID.
    check_approval()
    claim = "social-campaign:" + calendar._sign(str(principal.user.community_chat_profile_id), plan["campaign"])
    fingerprint = calendar._sign(rows, plan["files"])
    if not cache.add(claim, fingerprint, timeout=CLAIM_SECONDS) and cache.get(claim) != fingerprint:
        raise ValidationError("That campaign ID was used for a different approval. Check the calendar.")
    outcomes = []
    for row in rows:
        data = row["data"].copy()
        account = accounts[data["account_id"]]
        outcome = {**_identity(account), "requestId": data["request_id"], "confirmed": False}
        outcomes.append(outcome)

        def claim_create():
            # Preflight already searched by the marker. A missing job after an attempted
            # write could be in flight, deleted, or hidden. Never submit it a second time.
            if not cache.add("social-attempt:" + data["request_id"], True, timeout=CLAIM_SECONDS):
                raise calendar.CalendarError("unverified")

        try:
            check_approval()
            calendar._when(data["scheduled_for"])
            _check_ref(principal, accounts, row)
            if account.platform == "tiktok":
                data["consent"] = True
                check = dict(data)
                if row["file"] is not None:
                    check[_media_field(row["info"])] = True
                current = _tiktok(account.client(), account, check)
                if current["creatorNickname"] != row["review"]["tiktok"]["creatorNickname"]:
                    raise calendar.CalendarError("conflict")
            if row["file"] is not None:
                media = sources[row["file"]].inspect(account)
                _duration(data, account, row["info"])
                if ingest.describe(media) != row["info"]:
                    raise calendar.CalendarError("conflict")
                _, record = ingest.publish(principal.user, account, data["request_id"], media, check_approval,
                                           scope=plan["scope"])
                data[_media_field(row["info"])] = record["url"]
            result = calendar.write(principal.user, data, selection=[row["identity"]],
                                    before_create=check_approval, claim_create=claim_create)
            outcome.update(confirmed=True, post=socials._post(result["post"]))
            # Only report options after the independent detail GET has matched them.
            if account.platform == "tiktok":
                outcome["verifiedOptions"] = {k: row["review"]["tiktok"][k]
                                              for k in ("audience", "ownBrand", "comments", "duet", "stitch")}
            else:
                outcome["verifiedOptions"] = row["review"]["options"]
        except (calendar.CalendarError, ValidationError, ZernioError) as exc:
            code = exc.code if isinstance(exc, calendar.CalendarError) else (
                "invalid" if isinstance(exc, ValidationError) else "unavailable")
            outcome.update(error=code, detail=calendar.ERRORS[code][1])
    recheck()
    return {"campaignId": plan["campaign"], "confirmed": all(o["confirmed"] for o in outcomes),
            "outcomes": outcomes, "deliveryConfirmed": False}


def call(principal, name, args, accounts, selection):
    """Require current session, grant and exact selection through slow upload and write steps."""
    def recheck():
        live = socials._recheck_selection(principal, selection)
        if live.grant.get("socialCampaigns") is not True or _scope(live) != _scope(principal):
            raise PermissionDenied("Reconnect to review Socials access.")

    with ExitStack() as stack:
        try:
            if name == "preview_social_campaign":
                return _preview(principal, args, accounts, stack, recheck)
            if args.get("confirmed") is not True:
                raise ValidationError("Obtain explicit approval before uploading or scheduling.")
            if name == "schedule_social_campaign":
                return _schedule(principal, args, accounts, stack, recheck)
            if name != "upload_social_media" or set(args) != {"confirmed", "accountId", "requestId", "file"}:
                raise ValidationError("Choose a file and an authorised account.")
            account = _account(accounts, args["accountId"])
            request = calendar._uuid(args["requestId"])
            source, = social_files.download(stack, [args["file"]], {0})
            ref, record = ingest.publish(principal.user, account, request, source.inspect(account), recheck,
                                         scope=_scope(principal))
            return {**_identity(account), "mediaRef": ref, "media": record["media"], "public": True,
                    "maxLifetimeSeconds": ingest.TTL}
        except ZernioError:
            raise calendar.CalendarError("unavailable") from None
