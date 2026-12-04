"""Regressions for taking a saved comment to a current, private directory review."""

from contextlib import nullcontext
from types import SimpleNamespace as Obj
from unittest.mock import Mock, patch
from uuid import uuid4
import base64
import hashlib

from django.test import SimpleTestCase
from rest_framework.response import Response

from . import website_feedback_listing as listing, website_moved_feedback as moved
from .website_contract import WebsiteAuthorityError


class ListingTests(SimpleTestCase):
    def test_original_candidate_current_head_and_review_must_own_the_same_file(self):
        site = Obj(app_root="app")
        raw = b"one template"
        blob = hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
        row = dict(
            path="app/src/pages/articles/index.astro", type="blob", mode="100644", sha=blob, size=len(raw)
        )
        tree = {"truncated": False, "tree": [row]}
        data = {
            "encoding": "base64",
            "size": len(raw),
            "sha": blob,
            "content": base64.b64encode(raw).decode(),
        }
        with patch.object(listing, "_read", side_effect=[tree, tree, tree, data]) as read:
            self.assertEqual(
                listing.unchanged_listing(site, "/articles", "1" * 40, "2" * 40, "3" * 40),
                (blob, raw.decode()),
            )
            self.assertEqual(read.call_count, 4)
        for changed in (
            {"truncated": True, "tree": [row]},
            {"truncated": False, "tree": [row, {**row, "path": "app/public/articles.html"}]},
            {"truncated": False, "tree": [{**row, "mode": "120000"}]},
            {"truncated": False, "tree": [{**row, "sha": "1" * 40}]},
        ):
            with (
                patch.object(listing, "_read", side_effect=[tree, changed]),
                self.assertRaises(WebsiteAuthorityError),
            ):
                listing.unchanged_listing(site, "/articles", "1" * 40, "2" * 40)
        with (
            patch.object(listing, "_read", side_effect=[tree, {**data, "content": "YQ=="}]),
            self.assertRaises(WebsiteAuthorityError),
        ):
            listing.unchanged_listing(site, "/articles", "1" * 40)


class RecoveryTests(SimpleTestCase):
    def setUp(self):
        self.user = Obj(pk=18)
        self.site = Obj(pk=uuid4(), organization=Obj(pk=2), configuration_version=21, branch="main")
        self.run = Obj(pk=1, run_id="original", result={})
        self.target = Obj(pk=2, run_id="fresh", result={"branch_name": "review/fresh"})
        self.head = "c" * 40
        self.public = {"operationId": str(uuid4()), "batchId": str(uuid4()), "previewRevision": "f" * 64}
        self.identity = {"batch_id": self.public["batchId"]}
        self.source = {"candidate_sha": "1" * 40, "default_sha": "2" * 40}
        self.note = Obj(
            pk=uuid4(),
            component_id="element-" + "a" * 28,
            actor_id=3,
            body="remove this component",
            component_label="ARTICLES",
            component_type="text",
            context={"pageUrl": "/articles"},
            anchor={},
        )
        self.note.id = self.note.pk
        self.context = Obj(company=Obj(pk=uuid4()))
        self.mock(moved.feedback, "_candidate", return_value=(self.public, self.identity, self.source, None))
        self.mock(moved, "observed_source_sha", return_value=self.head)
        self.mock(moved, "_pin", return_value=(self.note, "/articles", {}))
        self.verify = self.mock(moved, "verify_repository_head")
        self.mock(moved, "contract_for", return_value={})
        self.mock(moved, "deletion_epoch", return_value=0)
        self.reviewer = self.mock(moved, "require_feedback_reviewer")
        self.mock(moved, "require_writable")

    def mock(self, obj, name, **args):
        return self.enterContext(patch.object(obj, name, **args))

    def call(self, data=None):
        return moved.handle(
            self.run, self.site, self.context, Obj(user=self.user, data=data or {}), submit=data is not None
        )

    def test_read_never_dispatches_and_mutation_binds_actor_source_and_stable_key(self):
        from .vibe_marketing_views import VibeMarketingScanView

        self.mock(moved, "_phase", return_value={"phase": "scan"})
        self.mock(moved, "authority_guard", return_value=nullcontext(self.site))
        dispatch = self.mock(
            VibeMarketingScanView, "post", return_value=Response({"runId": "scan"}, status=202)
        )
        offer = self.call().data["recovery"]
        self.assertEqual(offer["targetSha"], self.head)
        dispatch.assert_not_called()
        for key in ("batchId", "previewRevision", "phase", "configurationRevision", "targetSha"):
            with self.assertRaises(WebsiteAuthorityError):
                self.call({**offer, key: "changed"})
        dispatch.assert_not_called()
        keys = []
        for _ in range(2):
            self.assertEqual(self.call(offer).data, {"status": "advanced"})
            req = dispatch.call_args.args[0]
            self.assertIs(req.user, self.user)
            self.assertEqual(req.data["expected_source_sha"], self.head)
            self.assertEqual(req.data["company_id"], str(self.context.company.pk))
            keys.append(req.headers["Idempotency-Key"])
        self.assertEqual(keys[0], keys[1])

    def test_carry_materializes_once_with_original_author_and_leaves_historical_comments_alone(self):
        phase = {"phase": "carry", "successorId": "fresh", "newRevision": "d" * 64}
        self.mock(moved, "_phase", return_value=phase)
        self.mock(moved, "_started", return_value=self.target)
        self.mock(
            moved.visual,
            "visual_for",
            return_value=(
                {
                    "revision": phase["newRevision"],
                    "candidate_sha": "4" * 40,
                    "directory": {"route": "/articles"},
                },
                self.site,
            ),
        )
        self.mock(moved, "verify_review_ref")
        self.mock(moved, "unchanged_listing", return_value=("5" * 40, "source"))
        self.mock(moved, "_worker", return_value="element-" + "b" * 28)
        self.mock(moved, "authority_guard", return_value=nullcontext(self.site))
        runs = self.mock(moved.ContentFactoryRun, "objects")
        rows = runs.select_for_update.return_value
        rows.get.side_effect = [self.run, self.target, self.run, self.target]
        self.mock(moved.feedback, "_restorable_comments", return_value=([self.note], {}))
        comments = self.mock(moved.Comment, "objects")
        comments.create.return_value = Obj(id=uuid4())
        offer = self.call().data["recovery"]
        self.reviewer.side_effect = moved._changed()
        with self.assertRaises(WebsiteAuthorityError):
            self.call(offer)
        self.reviewer.assert_called_with(self.user, self.site)
        comments.create.assert_not_called()
        self.reviewer.side_effect = None
        self.call(offer)
        fields = comments.create.call_args.kwargs
        self.assertIs(fields["run"], self.target)
        self.assertEqual(fields["actor_id"], self.note.actor_id)
        self.assertEqual(fields["body"], self.note.body)
        self.assertEqual(fields["context"]["sourceCommentId"], str(self.note.id))
        self.assertEqual(fields["component_id"], "element-" + "b" * 28)
        updated = runs.filter.return_value.update.call_args.kwargs["result"]
        self.assertEqual(updated[moved.RECORD][offer["batchId"]]["founderId"], str(self.user.pk))
        moved._phase.side_effect = [phase, {"phase": "ready", "successorId": "fresh"}]
        self.call(offer)
        comments.create.assert_called_once()
