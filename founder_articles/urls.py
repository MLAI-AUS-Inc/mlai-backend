from django.urls import path, re_path

from . import views

urlpatterns = [
    path("articles", views.ArticlesView.as_view(), name="founder-articles"),
    path("articles/<uuid:article_id>", views.ArticleView.as_view(), name="founder-article"),
    path("articles/<uuid:article_id>/copy", views.ArticleCopyView.as_view(), name="founder-article-copy"),
    path("articles/<uuid:article_id>/prepare", views.ArticlePrepareView.as_view(), name="founder-article-prepare"),
    path("articles/<uuid:article_id>/built", views.ArticleBuiltView.as_view(), name="founder-article-built"),
    re_path(r"^articles/(?P<article_id>[0-9a-f-]{36})/page/(?P<action>edits|undo|redo|latest|change|picture)$",
            views.ArticlePageActionView.as_view(), name="founder-article-page-action"),
    path("article-page/<str:token>/", views.ArticlePageView.as_view(), name="founder-article-page"),
    path("built-page/<str:token>/", views.BuiltPageView.as_view(), name="founder-built-page"),
]
