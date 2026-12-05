"""Private updates for people the founder invited by email. No account needed.

``shared/<token>/`` checks the personal link, sets a cookie for this path only
and redirects, so the link does not stay in the address bar. Opening is a plain
GET with no other effect, because mail scanners open links before people do.
Nothing here signs anyone in to MLAI.
"""
from django.conf import settings
from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from rest_framework.permissions import AllowAny
from rest_framework.renderers import JSONRenderer, TemplateHTMLRenderer
from rest_framework.views import APIView

from community_chat.throttles import CommunityChatScopedThrottle
from founder_tools import update_viewers
from founder_tools.share_email import update_label
from founder_tools.startup_invite_email import frontend_origin

from .presentation import update_payload
from .public_views import public_sections
from .publication import approved_private, community_feed_order

INACTIVE = ("This link is no longer active", "Ask the founder to share their updates with you again.")


def cookie_path():
    return reverse("chat_startups_shared_home").rsplit("/", 2)[0] + "/"


class GuestView(APIView):
    authentication_classes = ()
    permission_classes = (AllowAny,)
    renderer_classes = (TemplateHTMLRenderer, JSONRenderer)
    throttle_classes = (CommunityChatScopedThrottle,)
    community_chat_throttle_scope = "community_chat_home"

    def notice(self, request, title, body="", forms=(), status=200):
        return render(request, "community_chat/startups/shared_notice.html",
                      {"title": title, "body": body, "forms": forms}, status=status)

    def inactive(self, request):
        return self.notice(request, *INACTIVE, status=404)

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        response["X-Robots-Tag"] = "noindex, nofollow"
        response["Content-Security-Policy"] = ("default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
                                               "frame-ancestors 'none'; form-action 'self'")
        response["Referrer-Policy"] = "no-referrer"
        return response


def _shared_rows(viewer):
    return community_feed_order(approved_private(organization_ids=[viewer.organization_id]))


class GuestOpenView(GuestView):
    http_method_names = ["get", "head", "options"]

    def get(self, request, token):
        viewer, update_id, state = update_viewers.read_link_token(token)
        if viewer is None:
            return self.inactive(request)
        if state == "expired":
            return self.notice(
                request, "This link has expired",
                f"We can email a new link to {update_viewers.mask_email(update_viewers.recipient(viewer))}.",
                forms=[{"action": reverse("chat_startups_shared_renew", kwargs={"token": token}),
                        "label": "Email me a new link", "fields": ()}])
        target = (reverse("chat_startups_shared_update", kwargs={"update_id": update_id})
                  if update_id else reverse("chat_startups_shared_home"))
        response = HttpResponseRedirect(target, status=303)
        response.set_cookie(update_viewers.COOKIE_NAME, update_viewers.make_cookie(viewer),
                            max_age=int(update_viewers.COOKIE_MAX_AGE.total_seconds()), path=cookie_path(),
                            secure=not settings.DEBUG, httponly=True, samesite="Lax")
        return response


class GuestReader(GuestView):
    http_method_names = ["get", "head", "options"]

    def viewer(self, request):
        return update_viewers.read_cookie(request.COOKIES.get(update_viewers.COOKIE_NAME))


class GuestHomeView(GuestReader):
    def get(self, request):
        viewer = self.viewer(request)
        if viewer is None:
            return self.inactive(request)
        latest = _shared_rows(viewer).first()
        if latest is None:
            return self.notice(request, "Nothing shared yet",
                               "You'll get an email when the next private update is ready.")
        return HttpResponseRedirect(reverse("chat_startups_shared_update", kwargs={"update_id": latest.pk}), status=303)


class GuestUpdateView(GuestReader):
    def get(self, request, update_id):
        viewer = self.viewer(request)
        if viewer is None:
            return self.inactive(request)
        rows = list(_shared_rows(viewer)[:24])
        draft = next((row for row in rows if row.pk == update_id), None)
        if draft is None:
            return self.inactive(request)
        update_viewers.mark_opened(viewer)
        update = update_payload(draft, published=True, community=True)
        from startup_updates.financial_history import history_chart_context
        token = update_viewers.make_link_token(viewer)
        inviter = viewer.invited_by
        shared = {
            "recipient_masked": update_viewers.mask_email(update_viewers.recipient(viewer)),
            "inviter_name": (getattr(inviter, "full_name", "") or "").strip() if inviter else "",
            "earlier": [{"label": update_label(row),
                         "url": reverse("chat_startups_shared_update", kwargs={"update_id": row.pk})}
                        for row in rows if row.pk != draft.pk][:12],
            "join_url": f"{frontend_origin()}/" if frontend_origin() else "https://chat.mlai.au/",
            "stop_url": reverse("chat_startups_shared_stop", kwargs={"token": token}),
        }
        return render(request, "community_chat/startups/public_update.html", {
            "update": update, "sections": public_sections(update), "metrics": [],
            "financial_history": history_chart_context(update.get("financialHistory")), "shared": shared,
        })


class GuestRenewView(GuestView):
    http_method_names = ["post", "options"]

    def post(self, request, token):
        viewer, _, state = update_viewers.read_link_token(token)
        if viewer is None:
            return self.inactive(request)
        update_viewers.renew(viewer)
        # The same words whether or not a fresh email was queued just now.
        return self.notice(request, "Check your email",
                           f"We sent a new link to {update_viewers.mask_email(update_viewers.recipient(viewer))}. "
                           "It can take a minute to arrive.")


class GuestStopView(GuestView):
    """GET only shows buttons: scanners must never stop someone's emails."""
    http_method_names = ["get", "post", "options"]

    def get(self, request, token):
        viewer, _, _ = update_viewers.read_link_token(token)
        if viewer is None:
            return self.inactive(request)
        name = viewer.organization.name or "this startup"
        action = reverse("chat_startups_shared_stop", kwargs={"token": token})
        return self.notice(request, "Stop these emails?",
                           "You can still open links you already have.",
                           forms=[{"action": action, "label": f"Stop emails about {name}", "fields": (("scope", "startup"),)},
                                  {"action": action, "label": "Never email me about startup updates",
                                   "fields": (("scope", "all"),), "secondary": True}])

    def post(self, request, token):
        viewer, _, _ = update_viewers.read_link_token(token)
        if viewer is None:
            return self.inactive(request)
        if request.POST.get("scope") == "all":
            update_viewers.suppress(update_viewers.recipient(viewer))
            return self.notice(request, "Done", "We won't email you about startup updates again.")
        update_viewers.mute(viewer)
        return self.notice(request, "Done", "We won't email you about this startup's updates again.")
