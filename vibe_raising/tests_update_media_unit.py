"""Omission versus explicit clears for monthly-update source/video metadata."""

from copy import deepcopy

from django.test import SimpleTestCase

from vibe_raising.serializers import VibeRaisingMonthlyUpdateUpsertSerializer
from vibe_raising.update_media import preserve_omitted_update_media
from vibe_raising.views import _build_manual_structured_memo


class UpdateMediaTests(SimpleTestCase):
    def setUp(self):
        self.previous = {
            "source_url": "https://example.test/original-source",
            "video_url": "https://example.test/original-video.mp4",
            "video": {"url": "https://example.test/original-video.mp4", "storage_path": "same-owner/video.mp4",
                      "content_type": "video/mp4", "original_filename": "original.mp4", "file_size_bytes": 42},
            "highlights": ["Old narrative"], "financial_snapshot": {"private": True},
            "display_config": {"private": True}, "_audience_visibility": ["just_me"],
            "manual_documents": [{"id": "unrelated-document"}], "cover_image": {"id": "old-cover"},
            "progress_charts": [{"private": True}],
        }

    def save(self, **fields):
        serializer = VibeRaisingMonthlyUpdateUpsertSerializer(data={
            "month": "November", "year": 2026, "highlights": "New narrative", **fields,
        })
        serializer.is_valid(raise_exception=True)
        return preserve_omitted_update_media(_build_manual_structured_memo(serializer.validated_data),
                                            self.previous, serializer.validated_data)

    def test_chat_narrative_only_save_retains_exact_media_without_merging_other_memo_fields(self):
        before = deepcopy(self.previous)
        result = self.save()
        for field in ("source_url", "video_url", "video"):
            self.assertEqual(result[field], before[field])
        self.assertEqual(result["highlights"], ["New narrative"])
        for field in ("financial_snapshot", "display_config", "_audience_visibility", "manual_documents",
                      "cover_image", "progress_charts"):
            self.assertNotIn(field, result)
        result["video"]["storage_path"] = "changed-in-new-revision"
        self.assertEqual(self.previous, before, "Prior/approved revision must remain unchanged")

    def test_explicit_null_or_blank_source_and_video_url_clear_both_url_representations(self):
        for value in (None, ""):
            result = self.save(sourceUrl=value, videoUrl=value)
            self.assertNotIn("source_url", result)
            self.assertNotIn("video_url", result)
            self.assertNotIn("url", result["video"])
            self.assertEqual(result["video"]["storage_path"], self.previous["video"]["storage_path"])

    def test_website_full_video_reset_removes_whole_video_group(self):
        self.previous["video"]["prior_asset_metadata"] = {"preserved_when_omitted": True}
        result = self.save(videoUrl=None, videoStoragePath=None, videoContentType=None,
                           videoOriginalFilename=None, videoFileSizeBytes=None)
        self.assertNotIn("video_url", result)
        self.assertNotIn("video", result)
        self.assertEqual(result["source_url"], self.previous["source_url"])

    def test_partial_metadata_edit_or_clear_does_not_wipe_other_video_fields(self):
        result = self.save(video_original_filename="renamed.mp4", video_file_size_bytes=0, video_content_type=None)
        self.assertEqual(result["video"]["original_filename"], "renamed.mp4")
        self.assertEqual(result["video"]["file_size_bytes"], 0)
        self.assertNotIn("content_type", result["video"])
        self.assertEqual(result["video_url"], self.previous["video_url"])
        self.assertEqual(result["video"]["storage_path"], self.previous["video"]["storage_path"])

    def test_explicit_replacement_uses_validated_inputs_and_cannot_mutate_prior_revision(self):
        before = deepcopy(self.previous)
        result = self.save(source_url="https://example.test/new-source", video_url="https://example.test/new.mp4",
                           video_storage_path="same-owner/new.mp4", video_content_type="video/mp4",
                           video_original_filename="new.mp4", video_file_size_bytes=100)
        self.assertEqual(result["source_url"], "https://example.test/new-source")
        self.assertEqual(result["video_url"], "https://example.test/new.mp4")
        self.assertEqual(result["video"]["url"], result["video_url"])
        self.assertEqual(result["video"]["storage_path"], "same-owner/new.mp4")
        self.assertEqual(self.previous, before)

    def test_missing_previous_revision_never_imports_media_from_another_context(self):
        result = preserve_omitted_update_media({"highlights": ["New"]}, None, {})
        self.assertEqual(result, {"highlights": ["New"]})
