"""The public MLAI Wrapped share page. No sign-in or scripts. Ask crawlers not to index.

Every share route answers 404 unless the member's request is ready and they have
the public link switched on. ``media`` is the member's own link to a video or
poster media-intel keeps (``wrapped.media_url``); it needs no share link.
Addresses in the preview tags use the configured public origin
(``wrapped.share_base``), never the request's host, because the chat
deployment proxies ``/wrapped/*`` to this backend.
"""

import hashlib

from django.conf import settings
from django.core.cache import cache
from django.http import Http404, HttpResponse, HttpResponseRedirect
from django.shortcuts import render
from django.views.decorators.clickjacking import xframe_options_exempt
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods

from core.client_ip import trusted_client_ip

from . import media_intel_shows, wrapped, wrapped_card

MEDIA_HOST = "https://storage.googleapis.com"
PAGE_POLICY = (
    "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'; "
    "style-src 'self'; img-src 'self'; media-src {media}"
)
# X shows the player inside its own frame, so this one page may be framed.
EMBED_POLICY = (
    "default-src 'none'; base-uri 'none'; form-action 'none'; "
    "style-src 'self'; img-src 'self'; media-src {media}"
)
REPORT_WINDOW = 3600
PLAYER_SIZE = (1280, 720)


def _row(code):
    row = wrapped.shared(code)
    if row is None:
        raise Http404
    return row


def _harden(response, policy=PAGE_POLICY):
    # The video redirects to Google storage for an operator's upload, or to media-intel for an automatic one.
    response["Content-Security-Policy"] = policy.format(
        media=" ".join(["'self'", MEDIA_HOST, *media_intel_shows.file_origins()]))
    response["X-Robots-Tag"] = "noindex, nofollow"
    response["Referrer-Policy"] = "no-referrer"
    response["Cache-Control"] = "no-store"
    return response


def _first_name(row):
    name = (row.display_name.split() or [""])[0]
    return name if name and "@" not in name and row.display_name != "MLAI member" else ""


def _context(row, code):
    base = f"{wrapped.share_base()}/wrapped/{code}"
    first = _first_name(row) or "A member"
    width, height = PLAYER_SIZE
    return {
        "title": f"{first}'s MLAI Wrapped {row.year}",
        "description": f"Watch {first}’s year in photos from MLAI events around Australia.",
        "year": row.year,
        "page_url": base,
        "poster_url": f"{base}/poster.jpg",
        "video_url": f"{base}/video.mp4",
        "embed_url": f"{base}/embed",
        "make_url": f"{base}/make",
        "report_url": f"{base}/report",
        "poster": (dict(zip(("width", "height"), wrapped_card.SIZE))
                   if row.consent_version in wrapped.CAMERA_VERSIONS else row.poster),
        "video": row.video,
        "chat_url": str(getattr(settings, "COMMUNITY_CHAT_FRONTEND_URL", "") or "https://chat.mlai.au").rstrip("/"),
        "player_card": bool(getattr(settings, "COMMUNITY_CHAT_WRAPPED_X_PLAYER_CARD_ENABLED", False)),
        "player_width": row.video.get("width") or width,
        "player_height": row.video.get("height") or height,
    }


@require_GET
def page(request, code):
    row = _row(code)
    wrapped.count(row, "share_views")
    return _harden(render(request, "community_chat/wrapped_share.html", _context(row, code)))


@require_GET
@xframe_options_exempt
def embed(request, code):
    row = _row(code)
    return _harden(render(request, "community_chat/wrapped_embed.html", _context(row, code)), EMBED_POLICY)


@require_GET
def poster(request, code):
    row = _row(code)
    # A social site may retain the preview after revocation. Keep event
    # photos and the renderer’s potentially full-name still out of this image.
    if row.consent_version in wrapped.CAMERA_VERSIONS:
        data = wrapped_card.render(_first_name(row), row.year)
    else:
        data = wrapped.poster_bytes(row)
    response = HttpResponse(data, content_type="image/jpeg")
    return _harden(response)


@require_GET
def video(request, code):
    row = _row(code)
    try:
        return _harden(HttpResponseRedirect(wrapped.video_link(row)))
    except media_intel_shows.ShowError as error:
        return _unavailable(error)


@require_GET
def media(request, token, name):
    """A member's own link: on to a fresh media-intel link to their video or poster, while it is ready."""
    kind = "video" if name == "video.mp4" else "poster"
    row = wrapped.linked(token, kind)
    if row is None:
        raise Http404
    if kind == "poster" and wrapped.people.is_people(row):
        # A Wrapped cut has no poster of its own: its poster is the share card, with no photo in it.
        return _harden(HttpResponse(wrapped_card.render(_first_name(row), row.year), content_type="image/jpeg"))
    try:
        return _harden(HttpResponseRedirect(wrapped.maker.media_link(row, kind)))
    except media_intel_shows.ShowError as error:
        return _unavailable(error)


def _unavailable(error):
    """media-intel couldn't give a link: gone for good is "not found", anything else "try again"."""
    if not error.transient:
        raise Http404
    response = HttpResponse("Try again in a moment.", status=503, content_type="text/plain; charset=utf-8")
    response["Retry-After"] = "30"
    return _harden(response)


@require_GET
def make(request, code):
    """Count the press on "Make your own", then send the visitor to the invitation."""
    row = _row(code)
    wrapped.count(row, "invite_clicks")
    response = HttpResponseRedirect(
        str(getattr(settings, "COMMUNITY_CHAT_WRAPPED_INVITE_URL", "") or "https://mlai.au/community"))
    response["Cache-Control"] = "no-store"
    return response


@csrf_exempt  # A public form with no session: there is no authority for a forged post to borrow.
@require_http_methods(["GET", "POST"])
def report(request, code):
    row = _row(code)
    context = {**_context(row, code), "sent": False}
    if request.method == "POST":
        visitor = hashlib.sha256(f"{trusted_client_ip(request)}".encode()).hexdigest()[:32]
        # One counted report per visitor per video per hour; the page thanks them either way.
        if cache.add(f"wrapped-report:{row.pk}:{visitor}", 1, REPORT_WINDOW):
            wrapped.report(row)
        context["sent"] = True
    return _harden(render(request, "community_chat/wrapped_report.html", context))


@require_GET
def stylesheet(request):
    response = render(request, "community_chat/wrapped_share.css", content_type="text/css; charset=utf-8")
    response["Cache-Control"] = "public, max-age=3600"
    return response
