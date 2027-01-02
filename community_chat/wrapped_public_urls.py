"""Public MLAI Wrapped share routes, mounted at ``/wrapped/`` (no sign-in)."""

from django.urls import path, re_path

from . import wrapped_public as views

# The share code is ``secrets.token_urlsafe(12)``: 16 URL-safe characters.
CODE = r"(?P<code>[A-Za-z0-9_-]{16})"
# A signed ``wrapped.media_url`` token: base64url fields separated by colons.
TOKEN = r"(?P<token>[A-Za-z0-9_:-]{1,400})"

urlpatterns = [
    path("share.css", views.stylesheet, name="wrapped_share_stylesheet"),
    re_path(rf"^media/{TOKEN}/(?P<name>video\.mp4|poster\.jpg)$", views.media, name="wrapped_member_media"),
    re_path(rf"^{CODE}/?$", views.page, name="wrapped_share_page"),
    re_path(rf"^{CODE}/poster\.jpg$", views.poster, name="wrapped_share_poster"),
    re_path(rf"^{CODE}/video\.mp4$", views.video, name="wrapped_share_video"),
    re_path(rf"^{CODE}/embed/?$", views.embed, name="wrapped_share_embed"),
    re_path(rf"^{CODE}/make/?$", views.make, name="wrapped_share_make"),
    re_path(rf"^{CODE}/report/?$", views.report, name="wrapped_share_report"),
]
