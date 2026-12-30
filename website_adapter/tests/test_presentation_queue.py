"""Worker and publication boundary tests. No migrations, writes, network or model calls."""
import base64
from contextlib import nullcontext
import gzip
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from django.test import override_settings
from rest_framework.exceptions import ValidationError

from .. import changes, founder_views, presentation as qa, publishing, queue, views
from ..models import WebsiteChange, WebsiteJob, WebsiteSetup
from .test_presentation import Example, catalogue

_FULL = (qa.QUICK_ANSWERS, qa.ARTICLE_COMPONENTS)
_NATIVE = (*_FULL, qa.ARTICLE_NATIVE)


def native_catalogue():
    """A distinct program proof with the same presentation schema as the existing catalogue."""
    from founder_articles.component_spec import kit

    record = catalogue()
    method = record["method"]
    method["capabilities"] = list(_NATIVE)
    method["quick_answers"]["native"] = {"version": 1, "source": "a" * 64, "paper": "#ffffff", "ink": "#141414",
                                         "pieces": {"card": {"bg": "#def0ff", "radius": 12, "x": 18}}}
    method["article_components"] = kit(method["quick_answers"])
    for proof in ("quick_answers_proof", "article_components_proof"):
        record[proof]["method_digest"] = qa.method_digest(method)
    return record


class Claims(Example):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(queue.transaction, "atomic", return_value=nullcontext()))
        self.enterContext(patch.object(queue, "money_is_spent", return_value=False))
        self.enterContext(patch.object(queue.WebsiteConnection, "objects")).select_related.return_value.get.return_value = self.connection
        self.enterContext(patch.object(WebsiteSetup, "objects")).filter.return_value.defer.return_value.first.return_value = self.setup
        self.changes = self.enterContext(patch.object(WebsiteChange, "objects")).filter.return_value.order_by
        self.changes.return_value = []
        self.live = self.enterContext(patch.object(queue, "_as_live", return_value={}))
        self.enterContext(patch.object(queue, "_with_its_website", side_effect=lambda job, *args: (job.pk, args[-1])))
        self.next = self.enterContext(patch.object(queue, "_next"))

    @staticmethod
    def job(*articles, kind="publish", state="queued", attempts=0):
        job = WebsiteJob(kind=kind, state=state, attempts=attempts, request={"articles": list(articles)})
        job.save = Mock()
        return job

    def claim(self, *jobs, capable=False, capabilities=()):
        self.next.side_effect = [*jobs, None]
        return queue.claim("worker", WebsiteJob.KINDS, capabilities=[qa.QUICK_ANSWERS] if capable else capabilities)

    def test_full_method_routes_v1_and_v2_while_leaving_an_unrelated_plain_article_alone(self):
        self.full()
        plain = {**self.plain, "article_id": "unrelated"}
        for package in (self.first, self.package(schema=qa.QUICK_ANSWERS)):
            job = self.job(plain, package)
            for one in _FULL:
                self.assertIsNone(self.claim(job, capabilities=[one]))
                job.save.assert_not_called()
            ordinary = self.job(plain)
            self.assertEqual(self.claim(job, ordinary), (ordinary.pk, ordinary.request))
            self.assertEqual(self.claim(job, capabilities=_FULL)[0], job.pk)
            self.assertEqual(job.request["approved_layout"], qa.stamp(self.connection, self.setup))

    def test_full_live_replay_after_editing_away_the_last_component(self):
        self.full()
        self.live.return_value = {"live": {"a": self.first}}
        self.changes.return_value = [self.row]
        job = self.job(self.plain, state="working", attempts=2)
        self.assertIsNone(self.claim(job, capable=True))
        self.assertEqual(job.attempts, 2)
        expected = {**job.request, **self.live.return_value}
        self.assertEqual(self.claim(job, capabilities=_FULL), (job.pk, expected))

    def test_a_program_change_blocks_both_the_write_token_and_an_edit_of_the_live_version(self):
        self.full()
        publish = self.job(self.first)
        self.claim(publish, capabilities=_FULL)
        self.connection.state, self.connection.organization = "connected", object()
        held = SimpleNamespace(kind='publish', about=[], request=publish.request, approved_layout=publish.request["approved_layout"], connection=self.connection, asked_by=object(),
                               lease_until=publish.lease_until, stop="")
        WebsiteSetup.objects.filter.return_value.only.return_value.first.return_value = self.setup
        with patch.object(publishing, "connection_of", return_value=self.connection), patch.object(publishing, "may_publish", return_value=True):
            self.assertTrue(queue.may_write(held))
            self.setup.method["files"]["add_article.py"] = "different"
            self.assertFalse(queue.may_write(held))
        self.live.return_value = {"live": {"a": self.first}}
        self.changes.return_value = [self.row]
        edit = self.job(self.plain)
        edit.about = [queue.of_article("a", self.plain["version"])]
        self.assertIsNone(self.claim(edit, capabilities=_FULL))
        self.assertEqual((edit.state, edit.result, edit.attempts), ("cancelled", {"layout_changed": True}, 0))
        publish.state, publish.about = "queued", [queue.of_article("a", self.first["version"])]
        publish.saved = {"branch": "preserve"}
        self.assertIsNone(self.claim(publish, capabilities=_FULL))
        self.assertEqual((publish.state, publish.saved), ("needs_us", {"branch": "preserve"}))

    def test_removal_and_resumption_remember_v2_even_after_the_method_and_live_row_are_gone(self):
        self.full()
        self.setup.method = {}
        for kind in ("remove", "disconnect"):
            for state in ("live", "waiting", "publishing"):
                self.row.state = state
                self.changes.return_value = [self.row]
                job = self.job({"article_id": "a"}, kind=kind)
                self.assertIsNone(self.claim(job, capable=True))
                job.save.assert_not_called()
                self.assertNotIn("requires_article_components", self.claim(job, capabilities=_FULL)[1])
                self.changes.return_value = []
                job.state = "queued"
                self.assertIsNone(self.claim(job, capable=True))
                self.assertEqual(job.attempts, 1)
                self.assertEqual(self.claim(job, capabilities=_FULL)[0], job.pk)
        self.assertTrue(self.claim(self.job(self.plain)))

    def test_removal_of_all_pages_and_returned_page_keep_the_receipt_requirement(self):
        self.full()
        self.setup.method = {}
        self.changes.return_value = [self.row]
        remove = self.job(kind="remove")
        remove.request["all"] = True
        returned = self.job({"article_id": "a", "version": self.row.article_version})
        returned.about = [queue.THERE_AGAIN]
        for job in (remove, returned):
            self.assertIsNone(self.claim(job, capable=True))
            self.assertEqual(self.claim(job, capabilities=_FULL)[0], job.pk)
        unrelated = self.job({"article_id": "b"}, kind="remove")
        self.assertEqual(self.claim(unrelated)[0], unrelated.pk)

    @override_settings(ARTICLES_COMPONENTS_ORGANIZATIONS=["ours"], ARTICLES_QUICK_ANSWERS_ORGANIZATIONS=["ours"])
    def test_catalogue_is_offered_only_on_a_full_opted_in_connect_and_renegotiated_at_each_claim(self):
        job = self.job(kind="connect")
        self.assertEqual(self.claim(job, capabilities=_NATIVE)[1], {"articles": [], "quick_answers": True, "article_components": True})
        for partial in (_FULL, [qa.QUICK_ANSWERS, qa.ARTICLE_NATIVE], [qa.QUICK_ANSWERS]):
            job.state = "queued"
            self.assertEqual(self.claim(job, capabilities=partial)[1], {"articles": [], "quick_answers": True})
            self.assertNotIn("offered_article_native", job.request)
        job.state = "queued"
        self.assertEqual(self.claim(job, capabilities=[qa.ARTICLE_COMPONENTS])[1], {"articles": []})
        job.state = "queued"
        job.request["only"] = "look"
        self.assertNotIn("article_components", self.claim(job, capabilities=_NATIVE)[1])
        self.connection.organization_id = "elsewhere"
        self.assertEqual(self.claim(self.job(kind="connect"), capabilities=_NATIVE)[1], {"articles": []})

    @override_settings(ARTICLES_COMPONENTS_ORGANIZATIONS=["ours"], ARTICLES_QUICK_ANSWERS_ORGANIZATIONS=[])
    def test_catalogue_enrolment_is_independent_and_disabling_it_revokes_the_next_offer(self):
        job = self.job(kind="connect")
        self.assertEqual(self.claim(job, capabilities=_NATIVE)[1], {"articles": [], "quick_answers": True, "article_components": True})
        job.state = "queued"
        self.assertEqual(self.claim(job, capabilities=_FULL)[1], {"articles": []})
        job.state = "queued"
        with override_settings(ARTICLES_COMPONENTS_ORGANIZATIONS=[]):
            self.assertEqual(self.claim(job, capabilities=_NATIVE)[1], {"articles": []})
            self.full()
            self.assertTrue(self.claim(self.job(self.first), capabilities=_FULL))

    @override_settings(ARTICLES_COMPONENTS_ORGANIZATIONS=["ours"], ARTICLES_QUICK_ANSWERS_ORGANIZATIONS=["ours"])
    def test_only_a_finished_connection_that_negotiated_both_trials_saves_the_kit(self):
        existing = WebsiteSetup(connection_id=uuid4())
        existing.save = Mock()
        WebsiteSetup.objects.select_for_update.return_value.defer.return_value.filter.return_value.first.return_value = existing
        self.enterContext(patch.object(queue, "lock"))
        self.enterContext(patch.object(queue.transaction, "on_commit"))
        self.enterContext(patch.object(queue.older, "follow"))
        jobs = self.enterContext(patch.object(WebsiteJob, "objects"))
        jobs.filter.return_value.values_list.return_value.first.return_value = (existing.pk, "connect")
        for capabilities, result in ((_NATIVE, "later"), (_FULL, "done"), ([qa.QUICK_ANSWERS], "done"), (_NATIVE, "done")):
            job = self.job(kind="connect")
            job.connection_id = existing.pk
            jobs.select_for_update.return_value.defer.return_value.filter.return_value.first.return_value = job
            self.claim(job, capabilities=capabilities)
            # Exercise the entire completion body with fake rows, skipping the DB transaction decorator.
            queue.finish.__wrapped__(job.pk, "worker", {"state": result, "setup": native_catalogue()})
            self.assertEqual(qa.supports_native(existing.method), result == "done" and capabilities == _NATIVE)
        self.assertTrue(qa.supports_components(existing.method))
        queue._save_setup(existing.pk, {"facts": {"look_of": {"commit": "after", "their_code": "new-code"}}})
        self.assertFalse(qa.supported(existing.method))
        self.assertNotIn("article_components", existing.method)

    def test_native_methods_wait_for_all_three_capabilities_even_when_the_body_is_plain(self):
        self.setup.method = native_catalogue()["method"]
        native = self.package()
        quick = self.package(schema=qa.QUICK_ANSWERS)
        for kind in ("check", "publish"):
            for batch in ([native], [quick], [self.plain], [{**self.plain, "article_id": "b"}, native]):
                job = self.job(*batch, kind=kind)
                for missing in _NATIVE:
                    self.assertIsNone(self.claim(job, capabilities=[value for value in _NATIVE if value != missing]))
                    job.save.assert_not_called()
                self.assertEqual(self.claim(job, capabilities=_NATIVE), (job.pk, {"articles": batch}))
                self.assertIs(job.request["requires_article_native"], True)
                job.state = "queued"
                self.assertIsNone(self.claim(job, capabilities=_FULL))
                self.assertEqual(job.attempts, 1)
        self.setup.method = catalogue()["method"]
        self.assertTrue(self.claim(self.job(self.plain)))

    def test_native_live_replay_and_removal_remain_pinned_after_the_program_and_rows_change(self):
        self.setup.method = native_catalogue()["method"]
        article = self.package()
        self.row.article_version = article["version"]
        self.row.checked.update(presentation=article["version"], presentation_schema=qa.ARTICLE_COMPONENTS, presentation_native=True)
        self.changes.return_value = [self.row]
        self.live.return_value = {"live": {"a": article}}
        replay = self.job(self.plain, state="working", attempts=2)
        self.assertIsNone(self.claim(replay, capabilities=_FULL))
        self.assertEqual(replay.attempts, 2)
        self.assertEqual(self.claim(replay, capabilities=_NATIVE)[1], {"articles": [self.plain], **self.live.return_value})
        self.setup.method = {}
        self.live.return_value = {}
        for kind in ("disconnect", "remove"):
            for state in ("live", "waiting", "publishing"):
                self.row.state = state
                self.changes.return_value = [self.row]
                job = self.job(kind=kind)
                job.request["all"] = True
                job.request["requires_article_components"] = True  # An older receipt must never weaken a later one.
                self.assertIsNone(self.claim(job, capabilities=_FULL))
                job.save.assert_not_called()
                self.assertEqual(self.claim(job, capabilities=_NATIVE)[1], {"articles": [], "all": True})
                self.changes.return_value = []
                job.state = "queued"
                self.assertIsNone(self.claim(job, capabilities=_FULL))
                self.assertEqual(self.claim(job, capabilities=_NATIVE)[1], {"articles": [], "all": True})
        self.changes.return_value = [self.row]
        self.assertTrue(self.claim(self.job({"article_id": "other"}, kind="remove")))
        keep = self.job(kind="disconnect")
        keep.about = [queue.KEEP]
        self.assertTrue(self.claim(keep))

    @override_settings(ARTICLES_COMPONENTS_ORGANIZATIONS=frozenset({"automatic"}),
                       ARTICLES_QUICK_ANSWERS_ORGANIZATIONS=())
    def test_automatic_enrolment_requires_a_full_connect_with_a_positive_org_and_native_worker(self):
        from founder_articles.quick_answers import components_eligible

        for invalid in (None, True, 0, -1, "automatic", "1,2", "01", "9999999999999999999", uuid4()):
            self.assertFalse(components_eligible(invalid))
        for organization_id in (43, 123456):
            self.connection.organization_id = organization_id
            job = self.job(kind="connect")
            self.assertTrue(self.claim(job, capabilities=_NATIVE)[1]["article_components"])
            for capabilities in (_FULL, (), (qa.QUICK_ANSWERS,)):
                job = self.job(kind="connect")
                request = self.claim(job, capabilities=capabilities)[1]
                self.assertNotIn("article_components", request)
                self.assertNotIn("quick_answers", request)
            job = self.job(kind="connect")
            job.request = {"only": "look"}
            self.assertNotIn("article_components", self.claim(job, capabilities=_NATIVE)[1])

    def test_numeric_rollout_keys_select_the_connection_organization(self):
        from organizations.models import Organization
        from scripts.validate_articles_deploy_config import article_organization_ids

        organization = Organization(pk=43)
        self.connection.organization_id = organization.pk
        for value, enabled in (("17, 43", True), ("17, 143", False), ("43,disabled", False), ("43,0", False)):
            with self.subTest(value=value), override_settings(
                ARTICLES_COMPONENTS_ORGANIZATIONS=article_organization_ids(value),
                ARTICLES_QUICK_ANSWERS_ORGANIZATIONS=article_organization_ids("17"),
            ):
                job = self.job(kind="connect")
                request = self.claim(job, capabilities=_NATIVE)[1]
                self.assertEqual(request.get("article_components", False), enabled)
                self.assertEqual(request.get("quick_answers", False), enabled)

    @override_settings(ARTICLES_COMPONENTS_ORGANIZATIONS=["ours"], ARTICLES_QUICK_ANSWERS_ORGANIZATIONS=[])
    def test_paused_native_trial_resumes_only_with_the_right_reader_even_after_opt_out(self):
        job = self.job(kind="connect")
        self.assertTrue(self.claim(job, capabilities=_NATIVE)[1]["article_components"])
        job.saved = {"agent": {"practice": "partial"}}
        job.state = "queued"
        with override_settings(ARTICLES_COMPONENTS_ORGANIZATIONS=[]):
            self.assertIsNone(self.claim(job, capabilities=_FULL))
            self.assertEqual(self.claim(job, capabilities=_NATIVE)[1], {"articles": []})
            self.assertNotIn("offered_article_native", job.request)
            self.assertTrue(queue._native_reader(job))

    def test_losing_the_proof_does_not_downgrade_the_program_that_still_reads_article_elements(self):
        existing = WebsiteSetup(connection_id=uuid4())
        existing.save = Mock()
        WebsiteSetup.objects.select_for_update.return_value.defer.return_value.filter.return_value.first.return_value = existing
        # A catalogue worker leased before rollout can complete an older trial only.
        queue._save_setup(existing.pk, native_catalogue(), connected=True, components=True)
        self.assertFalse(qa.supported(existing.method))
        queue._save_setup(existing.pk, catalogue(), connected=True, components=True)
        self.assertTrue(qa.supports_components(existing.method))
        self.assertFalse(qa.native_program(existing))
        queue._save_setup(existing.pk, native_catalogue(), connected=True, components=True, native=True)
        self.assertTrue(qa.native_program(existing))
        queue._save_setup(existing.pk, {"facts": {"look_of": {"their_code": "new"}, "requires_article_native": False}})
        self.assertFalse(qa.supported(existing.method))
        self.assertNotIn("requires_article_native", queue._setup(existing)["facts"])
        self.assertEqual(qa.required({"articles": [self.plain]}, [], setup=existing, uses_method=True), _NATIVE)
        queue._save_setup(existing.pk, {"method": {}})
        self.assertFalse(qa.native_program(existing))
        self.assertNotIn("requires_article_native", existing.facts)

    def test_native_lease_marks_the_exact_change_on_heartbeat_and_on_completion(self):
        self.setup.method = native_catalogue()["method"]
        article = self.package()
        job = self.job(article)
        self.claim(job, capabilities=_NATIVE)
        row = WebsiteChange(connection_id=uuid4(), article_id="a", article_version=article["version"], kind="article")
        job.connection_id = row.connection_id
        row.save = Mock()
        check = {"passed": True, "presentation": article["version"], "answers": "a" * 64}
        updates = [{"id": str(row.pk), "check": check}]
        WebsiteChange.objects.select_for_update.return_value.filter.return_value = [row]
        WebsiteChange.objects.filter.return_value.aggregate.return_value = {"last": 1}
        with patch.object(queue, "_held", return_value=job):
            queue.beat.__wrapped__(job.pk, "worker", changes=updates)
        self.assertTrue(row.checked["presentation_native"])
        self.assertEqual(changes.sent(row, contents=False)["check"], check)
        row.checked = {}
        with (patch.object(queue, "lock"), patch.object(queue.transaction, "on_commit"), patch.object(queue.older, "follow"),
              patch.object(WebsiteJob, "objects") as jobs):
            jobs.filter.return_value.values_list.return_value.first.return_value = (job.connection_id, job.kind)
            jobs.select_for_update.return_value.defer.return_value.filter.return_value.first.return_value = job
            queue.finish.__wrapped__(job.pk, "worker", {"state": "done", "changes": updates})
        self.assertTrue(row.checked["presentation_native"])
        changes.save(row.connection_id, [{"id": str(row.pk), "check": {**check, "presentation_native": False}}])
        self.assertTrue(row.checked["presentation_native"])
        row.checked = {}
        changes.save(row.connection_id, [{"id": str(row.pk), "check": {**check, "presentation_native": True}}], packages=[article])
        self.assertNotIn("presentation_native", row.checked)

    def test_old_worker_skips_a_batch_before_leasing_and_continues_beyond_twenty(self):
        waiting = [self.job(self.first, self.plain) for _ in range(23)]
        plain = self.job(self.plain)
        self.assertEqual(self.claim(*waiting, plain), (plain.pk, plain.request))
        for job in waiting:
            job.save.assert_not_called()
            self.assertEqual((job.state, job.attempts), ("queued", 0))
        self.assertEqual((plain.state, plain.attempts), ("working", 1))

    def test_expired_lease_and_live_edit_are_never_reassigned_to_an_old_worker(self):
        job = self.job(self.plain, state="working", attempts=2)
        self.live.return_value = {"live": {"a": self.first}}
        self.changes.return_value = [self.row]
        with patch.object(changes, "what_is_on", return_value=[self.row]):
            self.assertIsNone(self.claim(job))
            job.save.assert_not_called()
            self.assertEqual(job.attempts, 2)
            sent = {**job.request, **self.live.return_value}
            self.assertEqual(self.claim(job, capable=True), (job.pk, sent))
            self.assertEqual(job.request["approved_layout"], qa.stamp(self.connection, self.setup))
            self.assertEqual(job.attempts, 3)

    def test_token_requires_the_same_approved_method_and_publish_rights(self):
        claimed = self.job(self.first)
        self.claim(claimed, capable=True)
        self.connection.state, self.connection.organization = "connected", object()
        job = SimpleNamespace(kind='publish', about=[], request=claimed.request, approved_layout=claimed.request["approved_layout"], connection=self.connection, asked_by=object(),
                              lease_until=claimed.lease_until, stop="")
        WebsiteSetup.objects.filter.return_value.only.return_value.first.return_value = self.setup
        with patch.object(publishing, "connection_of", return_value=self.connection), patch.object(publishing, "may_publish", return_value=True) as may:
            self.assertTrue(queue.may_write(job))
            may.return_value = False
            self.assertFalse(queue.may_write(job))
            may.return_value = True
            job.stop = "cancel"
            self.assertFalse(queue.may_write(job))
            job.stop = ""
            self.setup.method["files"]["add_article.py"] = "changed"
            self.assertFalse(queue.may_write(job))
        job.approved_layout = None
        job.stop = "cancel"
        self.assertFalse(queue.may_write(job), "the ordinary layout has the same authority boundary")

    def test_an_ordinary_check_can_refresh_the_look_but_cannot_promote_a_binding(self):
        existing = WebsiteSetup(connection_id=uuid4())
        existing.save = Mock()
        WebsiteSetup.objects.select_for_update.return_value.defer.return_value.filter.return_value.first.return_value = existing
        record = {k: v for k, v in vars(self.setup).items() if k != "connection_id"}
        queue._save_setup(existing.pk, record)
        self.assertFalse(qa.supported(existing.method))
        queue._save_setup(existing.pk, record, connected=True)
        self.assertTrue(qa.supported(existing.method))
        queue._save_setup(existing.pk, {"facts": {"look_of": {"commit": "more", "their_code": "code"}}})
        self.assertTrue(qa.supported(existing.method))
        queue._save_setup(existing.pk, {"facts": {"look_of": {"commit": "after", "their_code": "new-code"}}})
        self.assertFalse(qa.supported(existing.method))
        self.assertEqual(existing.method, qa.plain(self.setup.method))

    def test_a_refresh_of_the_same_shell_and_blocks_keeps_the_pin_and_its_original_look(self):
        record = {"v": 1, "page": "<title>%%MLAI:TITLE%%</title>%%MLAI:BODY%%", "blocks": {}}
        def saved(at):
            return gzip.compress(json.dumps(record).encode(), mtime=at)
        first = saved(1)
        existing = WebsiteSetup(connection_id=uuid4(), facts=self.setup.facts, method=self.setup.method, look=first, method_version=3)
        existing.save = Mock()
        WebsiteSetup.objects.select_for_update.return_value.defer.return_value.filter.return_value.first.return_value = existing
        updated = {"facts": {"look_of": {"commit": "more", "their_code": "more"}}, "look": base64.b64encode(saved(2)).decode()}
        queue._save_setup(existing.pk, updated)
        self.assertEqual((existing.method_version, existing.look), (3, first))
        self.assertTrue(qa.supported(existing.method))
        record["page"] = "<style>h3{font-weight:700}</style>" + record["page"]
        queue._save_setup(existing.pk, {"look": base64.b64encode(saved(3)).decode()})
        self.assertFalse(qa.supported(existing.method))
        self.assertEqual(existing.method_version, 4)

    def test_removal_uses_proof_even_when_nothing_to_render_remains(self):
        self.changes.return_value = [self.row]
        for kind in ("disconnect", "remove"):
            job = self.job({"article_id": "a"}, kind=kind)
            self.assertIsNone(self.claim(job))
            job.save.assert_not_called()
            self.assertEqual(self.claim(job, capable=True)[0], job.pk)

    def test_a_removed_or_discarded_pilot_version_cannot_strand_an_ordinary_job(self):
        removal = SimpleNamespace(kind="removal", state="live", takes_out=[self.row.pk])
        self.changes.return_value = [self.row, removal]
        self.assertTrue(self.claim(self.job(self.plain)))
        self.row.state = "dropped"
        self.changes.return_value = [self.row]
        self.assertTrue(self.claim(self.job(self.plain)))

    def test_stale_method_requires_another_review_instead_of_leasing(self):
        self.setup.method["files"]["add_article.py"] = "different"
        job = self.job(self.first)
        self.assertIsNone(self.claim(job, capable=True))
        self.assertEqual((job.state, job.attempts, job.result), ("cancelled", 0, {"layout_changed": True}))

    def test_a_possible_external_write_is_preserved_for_inspection(self):
        job = self.job(self.first)
        job.about = [queue.of_article("a", self.first["version"])]
        job.saved = {"branch": "keep"}
        self.setup.method = {}
        self.changes.return_value = [SimpleNamespace(state="publishing", kind="article", article_id="a",
                                                    article_version=self.first["version"], checked={})]
        self.assertIsNone(self.claim(job, capable=True))
        self.assertEqual((job.state, job.saved, job.attempts), ("needs_us", {"branch": "keep"}, 0))

    @override_settings(ARTICLES_QUICK_ANSWERS_ORGANIZATIONS=["ours"])
    def test_optional_proof_is_requested_only_for_capable_workers_and_opted_in_sites(self):
        job = self.job(kind="connect")
        self.assertIs(self.claim(job, capable=True)[1]["quick_answers"], True)
        job.state = "queued"
        self.assertNotIn("quick_answers", self.claim(job)[1])
        self.connection.organization_id = "elsewhere"
        self.assertNotIn("quick_answers", self.claim(self.job(kind="connect"), capable=True)[1])

    def test_a_string_instead_of_a_list_cannot_claim_capabilities(self):
        view = views.ClaimView()
        view.worker = "worker"
        for wrong in (qa.QUICK_ANSWERS, [None], [""]):
            view.said = {"kinds": ["publish"], "capabilities": wrong}
            with self.assertRaises(changes.NotAllowed):
                view.post(None)
        self.next.return_value = None
        view.said = {"kinds": ["publish"]}
        self.assertEqual(view.post(None).status_code, 204)


class Review(Example):
    def test_receipt_schema_comes_only_from_the_original_package_and_survives_changes(self):
        self.full()
        row = WebsiteChange(connection_id=uuid4(), article_id="a", article_version=self.first["version"], kind="article")
        row.save = Mock()
        check = {"passed": True, "presentation": self.first["version"], "answers": "b" * 64}
        with patch.object(WebsiteChange, "objects") as rows:
            rows.select_for_update.return_value.filter.return_value = [row]
            rows.filter.return_value.aggregate.return_value = {"last": 1}
            change = {"id": str(row.pk), "check": check}
            changes.save(row.connection_id, [change], packages=[self.first])
            self.assertTrue(qa.proved_change(row, qa.ARTICLE_COMPONENTS))
            self.assertEqual(changes.sent(row, contents=False)["check"], check)
            changes.save(row.connection_id, [{**change, "check": {**check, "presentation_schema": qa.QUICK_ANSWERS}}])
            self.assertTrue(qa.proved_change(row, qa.ARTICLE_COMPONENTS))
            with self.assertRaises(changes.NotAllowed):
                changes.save(row.connection_id, [{**change, "check": {"passed": True}}])

    def test_legacy_path_has_no_new_locks_and_enhanced_path_checks_rights_again(self):
        organization, user, article = object(), SimpleNamespace(pk=1), SimpleNamespace(pk=uuid4())
        app, order = Mock(), []
        website = SimpleNamespace(connection=self.connection, record=self.setup, standing={"state": "ready"}, brings_page=False, setup=None)
        asked = {"id": str(article.pk), "version": "legacy"}
        app.not_ready.return_value, app.package_of.return_value = "", self.plain
        app.reviewed.side_effect = lambda *args: order.append("review") or True
        app.of.return_value.order_by.return_value.select_for_update.return_value.filter.side_effect = lambda **kwargs: order.append("articles") or [article]
        self.enterContext(patch.object(publishing, "_written", return_value=app))
        self.enterContext(patch.object(publishing, "_articles", return_value=[article]))
        self.enterContext(patch.object(publishing, "connection_of", return_value=self.connection))
        self.enterContext(patch.object(publishing, "day_of", return_value="2026-12-28"))
        self.enterContext(patch.object(publishing.transaction, "atomic", return_value=nullcontext()))
        self.enterContext(patch.object(publishing, "Website", return_value=website))
        self.enterContext(patch.object(queue, "lock", side_effect=lambda *args: order.append("website")))
        may = self.enterContext(patch.object(publishing, "may_publish", return_value=True))
        enqueue = self.enterContext(patch.object(publishing, "_ask"))
        publishing.press(organization, user, articles=[asked])
        self.assertEqual(order, ["review", "website"])
        app.of.assert_not_called()
        enqueue.assert_called_once()
        order.clear()
        may.side_effect = [True, False]
        with self.assertRaises(publishing.CantPublish) as lost:
            publishing.press(organization, user, articles=[{**asked, "review": "new"}])
        self.assertEqual(lost.exception.status, 403)
        self.assertEqual(order, ["articles", "website"])
        enqueue.assert_called_once()
        order.clear()
        may.side_effect = [True, True]
        publishing.press(organization, user, articles=[{**asked, "review": "new"}])
        self.assertEqual(order, ["articles", "website", "review"])

    def test_a_review_must_match_and_cannot_be_retained_in_a_job(self):
        article, user = SimpleNamespace(pk=uuid4()), object()
        website = SimpleNamespace(connection=self.connection, record=self.setup)
        app = Mock()
        package = {**self.first, "article_id": str(article.pk)}
        app.not_ready.return_value, app.package_of.return_value = "", package
        asked = founder_views._versions([{"id": str(article.pk), "version": package["version"], "review": "secret", "extra": 1}])
        self.assertNotIn("extra", asked[0])
        with patch.object(publishing, "_articles", return_value=[article]), patch.object(publishing, "_written", return_value=app), \
                patch.object(publishing, "day_of", return_value="2026-12-28"):
            def press():
                return publishing._packages(None, asked, "", user=user, website=website)
            app.reviewed.return_value = False
            with self.assertRaises(publishing.CantPublish):
                press()
            app.reviewed.assert_called_once_with(article, user, "secret", self.connection, self.setup)
            app.reviewed.return_value = True
            self.assertEqual(list(press().values()), [{**package, "date": "2026-12-28"}])
            self.connection.generation += 1
            with self.assertRaises(publishing.CantPublish):
                press()

    def test_an_unrelated_legacy_press_is_not_folded_into_a_pilot_batch(self):
        for pending, pressed in ((self.plain, self.first), (self.first, self.plain)):
            old = WebsiteJob(kind="publish", about=["a:old"], request={"articles": [pending]})
            website = SimpleNamespace(jobs=[], publishing=lambda: [old], is_live=lambda article: False)
            with patch.object(queue, "stop") as stop:
                self.assertEqual(publishing._make_way(website, {"b:new": {**pressed, "article_id": "b"}}), {})
                stop.assert_not_called()

    def test_a_review_is_bounded_optional_text(self):
        press = {"id": str(uuid4()), "version": "old"}
        self.assertEqual(founder_views._versions([press]), [press])
        for value in (True, "x" * 4097, {}):
            with self.assertRaises(ValidationError):
                founder_views._versions([{**press, "review": value}])

    def test_exact_version_proof_is_required_to_accept_a_checked_enhanced_row(self):
        row = WebsiteChange(connection_id=uuid4(), article_id="a", article_version=self.first["version"], kind="article")
        row.save = Mock()
        with patch.object(WebsiteChange, "objects") as rows:
            rows.select_for_update.return_value.filter.return_value = [row]
            rows.filter.return_value.aggregate.return_value = {"last": 1}
            def receive(check):
                changes.save(row.connection_id, [{"id": str(row.pk), "check": check}], packages=[self.first])
            for evidence in ({"passed": True}, {"passed": True, "presentation": "older"}):
                with self.assertRaises(changes.NotAllowed):
                    receive(evidence)
            row.save.assert_not_called()
            receive({"passed": True, "presentation": self.first["version"], "answers": "a" * 64})
            row.save.assert_called_once()
