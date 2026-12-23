from django.urls import re_path

from . import founder_views

urlpatterns = [
    re_path(r"^publishing/?$", founder_views.PublishingView.as_view(), name="website-publishing"),
]
