from django.urls import re_path

from . import founder_views

urlpatterns = [
    re_path(r"^website/?$", founder_views.WebsiteView.as_view(), name="website"),
    re_path(r"^website/repositories/?$", founder_views.RepositoriesView.as_view(), name="website-repositories"),
    re_path(r"^website/github/?$", founder_views.GitHubView.as_view(), name="website-github"),
    re_path(r"^publishing/?$", founder_views.PublishingView.as_view(), name="website-publishing"),
    re_path(r"^leaving/?$", founder_views.LeavingView.as_view(), name="website-leaving"),
    re_path(r"^leaving/by-hand/?$", founder_views.ByHandView.as_view(), name="website-leaving-by-hand"),
]
