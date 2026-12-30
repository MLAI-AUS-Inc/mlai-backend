"""The two tables behind a founder's articles: the article, and every change made to it."""
import uuid

from django.conf import settings
from django.db import models


class Article(models.Model):
    """One finished article, kept here for as long as the startup is, whatever happens to the run that wrote it."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey("organizations.Organization", on_delete=models.CASCADE, related_name="founder_articles")
    run = models.OneToOneField("workflow_runs.ContentFactoryRun", null=True, blank=True, on_delete=models.SET_NULL,
                               related_name="founder_article")
    document = models.JSONField(help_text="The article as document.py describes it, with every change so far.")
    number = models.PositiveIntegerField(default=0, help_text="The number of the last change.")
    working = models.JSONField(default=dict, blank=True, help_text="Changes that were asked for and are still being made, by part.")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=["organization", "-updated_at"], name="founder_article_recent")]

    def __str__(self):
        return f"{self.document.get('title', '')} ({self.pk})"


class ArticleEdit(models.Model):
    """One change to an article, with what was there before and after. Rows are only ever added."""

    EDIT, UNDO, REDO, REWRITE, PICTURE = "edit", "undo", "redo", "rewrite", "picture"

    article = models.ForeignKey(Article, on_delete=models.CASCADE, related_name="edits")
    number = models.PositiveIntegerField()
    press = models.CharField(max_length=64, help_text="The app's own name for this save, so that sending it twice keeps it once.")
    kind = models.CharField(max_length=16, default=EDIT)
    takes_back = models.PositiveIntegerField(null=True, blank=True, help_text="The number of the change an undo or a redo is about.")
    change = models.JSONField()
    made_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["article", "number"], name="founder_article_edit_number"),
                       models.UniqueConstraint(fields=["article", "press"], name="founder_article_edit_press")]
        ordering = ["article", "-number"]

    def __str__(self):
        return f"{self.article_id} #{self.number} {self.kind}"
