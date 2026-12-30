"""Private article brief lifecycle with synthetic devices only. No database or external services."""
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from .article_briefs import ArticleBriefService, BriefError, MAX_BYTES
from .editorial_catalog import approve_catalog, update_catalog
from .tests_editorial_catalog_unit import approval_payload, approved_catalog, edit_payload

NOW = datetime(2026, 12, 2, 1, tzinfo=timezone.utc)
ONCE = {"mode": "article_only", "description": "Melbourne renters"}
APPROVED = {"mode": "approved", "id": "BUILDER", "version": 1, "description": "Show tested work"}
OFFER = {"mode": "offer", "id": "studio", "version": 1, "label": "Apply", "url": "/studio#apply"}
CHOICE = {"candidateId": "idea_1", "runId": "run_1", "resultRevision": 1}
SOURCE = {**CHOICE, "originalTitle": "A garden for a shady balcony", "query": "shade loving herbs"}
BRIEF = {
    "initialIdea": "Growing herbs on a balcony", "reviewTitle": "Balcony gardening",
    "writerNotes": "Use pots only.\nNo drilling.  ", "privateNotes": "Do not send this to the writer.",
    "articleMarket": {"city": "Melbourne", "country": "AU", "language": "en"},
    "researchMarket": {"country": "AU", "language": "en"},
    "reader": APPROVED, "ending": OFFER, "author": {"id": "author_a", "name": "Alex", "version": 3},
    "voice": {"id": "plain", "label": "Practical", "version": 2}, "outline": ["Light", "Pots"],
    "acceptedProfileRevision": 7, "siteRevision": 3,
}


class Workspace:
    """A fresh scope for each request, with no implicit fallback to another company or user."""

    def __init__(self):
        self.rows = {}
        self.access = {(1, 10, 100), (2, 10, 100), (1, 20, 100), (1, 10, 200)}
        self.founders = {1}
        self.closed = False
        self.now = NOW
        self.strategy = approved_catalog()
        self.choices = {"idea_1": SOURCE}
        self.receipts = {}

    def device(self, owner=1, company=10, org=100):
        @contextmanager
        def open_scope(*, write=False):
            if self.closed or (owner, company, org) not in self.access:
                raise BriefError(404, "brief_not_found", "Unavailable.")
            yield _Session(self, owner, company, org)
        return ArticleBriefService(open_scope, now=lambda: self.now)


class _Session:
    company_name = "Banksia Studio"

    def __init__(self, workspace, owner_id, company_id, organization_id):
        self.workspace = workspace
        self.ids = dict(owner_id=owner_id, company_id=company_id, organization_id=organization_id)
        self.can_use_one_off = owner_id in workspace.founders
        self.strategy = workspace.strategy

    def matching(self, **filters):
        return [r for r in self.workspace.rows.values() if all(
            getattr(r, key) == value for key, value in {**filters, **self.ids}.items())]

    def active(self):
        return sorted(self.matching(discarded_at=None), key=lambda row: row.saved_at, reverse=True)

    def active_count(self):
        return len(self.active())

    def find(self, **filters):
        return next(iter(self.matching(**filters)), None)

    def insert(self, **values):
        row = SimpleNamespace(**values, **self.ids, discarded_at=None)
        self.workspace.rows[row.pk] = row
        return row

    def replace(self, row, **values):
        row.revision += 1
        vars(row).update(values)
        return row

    def resolve_selection(self, choice):
        return self.workspace.choices.get(choice["candidateId"])

    def operations(self, pk):
        return deepcopy(self.workspace.receipts.get(pk, []))


class BriefTests(unittest.TestCase):
    def setUp(self):
        self.workspace = Workspace()
        self.phone = self.workspace.device()
        self.web = self.workspace.device()

    def refused(self, status, code, operation, *args):
        with self.assertRaises(BriefError) as raised:
            operation(*args)
        error = raised.exception
        self.assertEqual((error.status, error.payload["code"]), (status, code))
        self.assertNotIn(BRIEF["privateNotes"], str(error))
        return error.payload

    def test_resume_another_device_after_restart_does_not_restore_consent(self):
        initial, created = self.phone.create("first", BRIEF)
        self.assertTrue(created)
        self.assertEqual(initial["visibility"], "author_only")
        self.assertEqual(initial["revision"], 1)
        self.assertEqual({k: initial[k] for k in BRIEF}, BRIEF)
        self.workspace.now += timedelta(days=8)
        self.assertEqual(self.workspace.device().read(initial["id"]), initial)
        later, _ = self.web.create("second", {})
        self.assertEqual(self.phone.list(), [later, initial])
        self.assertNotIn("costConfirmed", initial)
        self.assertNotIn("quoteId", initial)

    def test_create_replay_after_edit_is_scoped_and_preserves_latest_copy(self):
        brief, _ = self.web.create("k", BRIEF)
        current = self.web.save(brief["id"], 1, {"reviewTitle": "New title"})
        self.assertEqual(self.phone.create("k", dict(reversed(list(BRIEF.items())))), (current, False))
        self.refused(409, "brief_key_conflict", self.web.create, "k", {"writerNotes": ""})
        self.assertEqual(self.web.list(), [current])
        for device in (self.workspace.device(owner=2), self.workspace.device(company=20), self.workspace.device(org=200)):
            self.assertEqual(device.list(), [])
            self.refused(404, "brief_not_found", device.read, brief["id"])
            self.refused(404, "brief_not_found", device.save, brief["id"], 1, BRIEF)
            self.refused(404, "brief_not_found", device.discard, brief["id"], 2)
            other, created = device.create("k", {})
            self.assertTrue(created)
            self.assertNotEqual(other["id"], brief["id"])

    def test_sparse_changes_preserve_blanks_and_inputs_are_copied(self):
        submitted = deepcopy(BRIEF)
        saved, _ = self.web.create("k", submitted)
        submitted["reader"]["version"] = 45
        saved["outline"].append("Hidden change")
        self.assertEqual(self.web.read(saved["id"])["outline"], BRIEF["outline"])
        clearing = {"writerNotes": "", "reviewTitle": "", "outline": [], "voice": None, "selection": None}
        changed = self.phone.save(saved["id"], 1, clearing)
        self.assertEqual({k: changed[k] for k in BRIEF}, {**BRIEF, **{k: v for k, v in clearing.items() if k in BRIEF}})
        self.assertEqual(self.phone.save(saved["id"], 2, clearing), changed)
        self.refused(400, "too_short", self.web.resolve_review, saved["id"], 2)

    def test_two_devices_conflict_copy_and_discard_preserve_submitted_orders(self):
        brief, _ = self.phone.create("k", BRIEF)
        pk = next(iter(self.workspace.rows))
        receipt = {"receiptId": "a", "requestState": "accepted"}
        self.workspace.receipts[pk] = [receipt]
        key = brief["id"]
        changed = self.web.save(key, 1, {"reviewTitle": "Growing in shade"})
        self.assertEqual(changed["activeOperations"], [receipt])
        edits = {"reviewTitle": "Growing in pots"}
        conflict = self.refused(409, "brief_changed", self.phone.save, key, 1, edits)
        self.assertEqual(conflict["differences"], [{"field": "reviewTitle"}])
        self.assertEqual(conflict["actions"], ["compare", "save_copy"])
        self.assertEqual(self.phone.read(key), changed)
        self.refused(409, "brief_changed", self.phone.resolve_review, key, 1)
        self.refused(409, "brief_changed", self.phone.discard, key, 1)
        copy, _ = self.phone.create("copy", {**BRIEF, **edits})
        self.assertEqual(self.web.discard(key, 2)["revision"], 3)
        self.assertEqual(self.web.list(), [copy])
        for operation, args in ((self.phone.read, (key,)), (self.phone.save, (key, 2, edits)),
                                (self.web.create, ("k", BRIEF)), (self.phone.resolve_review, (key, 2))):
            self.refused(410, "brief_discarded", operation, *args)
        self.assertEqual(self.workspace.rows[pk].content, {})
        self.assertIsNone(self.workspace.rows[pk].create_body_hash)
        self.assertEqual(self.workspace.receipts[pk], [receipt])

    def test_revocation_and_closure_apply_to_an_already_open_device(self):
        item, _ = self.phone.create("k", BRIEF)
        for event in ("revoked", "closed"):
            self.workspace.closed = event == "closed"
            if event == "revoked":
                self.workspace.access.clear()
            else:
                self.workspace.access.add((1, 10, 100))
            for operation, args in ((self.web.list, ()), (self.web.create, ("k", BRIEF)), (self.web.read, (item["id"],)),
                                    (self.web.discard, (item["id"], 1)), (self.web.save, (item["id"], 1, {}))):
                self.refused(404, "brief_not_found", operation, *args)

    def test_first_title_and_reader_unicode_boundaries_count_after_collapsing_spaces(self):
        item, _ = self.phone.create("k", {"initialIdea": "🌿" * 600})
        key = item["id"]
        revision = 1
        for field, limit in (("reviewTitle", 160), ("reader", 280)):
            for raw, length in (("🌿🌿", 2), ("\t🌿     🌿\n", 3), ("🌿" * limit, limit), ("🌿" * (limit + 1), limit + 1)):
                value = raw if field == "reviewTitle" else {**ONCE, "description": raw}
                if 3 <= length <= limit:
                    saved = self.phone.save(key, revision, {field: value})
                    revision += 1
                    text = saved["reviewTitle"] if field == "reviewTitle" else saved["reader"]["description"]
                    self.assertEqual(len(text), length)
                else:
                    code = "too_short" if length < 3 else "too_long"
                    error = self.refused(400, code, self.phone.save, key, revision, {field: value})
                    self.assertEqual(error["field"], field)
        self.assertEqual(self.web.read(key)["initialIdea"], "🌿" * 600)

    def test_edited_reader_drops_id_and_offer_and_never_approves_a_profile(self):
        original = deepcopy(self.workspace.strategy)
        item, _ = self.phone.create("k", BRIEF)
        key = item["id"]
        edited = {**APPROVED, "description": ONCE["description"]}
        updated = self.web.save(key, 1, {"reader": edited})
        self.assertEqual(updated["reader"], ONCE)
        self.assertIsNone(updated["ending"])
        self.assertEqual(self.phone.resolve_review(key, 2)["reader"], ONCE)
        self.refused(400, "offer_requires_approved_reader", self.web.save, key, 2, {"ending": OFFER})
        self.workspace.founders.clear()
        self.refused(403, "one_off_reader_forbidden", self.web.resolve_review, key, 2)
        self.refused(403, "one_off_reader_forbidden", self.web.create, "other", {"reader": ONCE})
        self.assertEqual(self.workspace.strategy, original)

    def test_approved_newer_version_is_not_an_implicit_one_off_reader(self):
        item, _ = self.phone.create("k", BRIEF)
        changes = edit_payload(self.workspace.strategy)
        changes["audience_options"][0].update(version=2, reader_task="Grow herbs", status="draft",
                                              approved_by=None, approved_at=None)
        changes["cta_options"][0].update(version=2, status="draft", approved_by=None, approved_at=None)
        updated = update_catalog(self.workspace.strategy, changes)
        self.workspace.strategy = approve_catalog(updated, approval_payload(updated), actor_id="user:1", approved_at=NOW)
        new_reader = {**APPROVED, "version": 2, "description": "Grow herbs"}
        refreshed = self.web.save(item["id"], 1, {"reader": new_reader})
        self.assertEqual(refreshed["reader"], new_reader)
        self.assertIsNone(refreshed["ending"])

    def test_writer_limits_market_and_empty_instruction_fields_match_worker(self):
        for change in ({"outline": [" "]}, {"outline": ["x"] * 51}, {"outline": ["x" * 1001]},
                       {"articleMarket": {"city": "  ", "country": "AU", "language": "en"}},
                       {"articleMarket": {"country": "AU", "language": "EN"}}, {"writerNotes": "x" * 10001}):
            self.refused(400, "invalid_brief", self.web.create, "k", change)
        item, _ = self.web.create("k", {"outline": ["x" * 1000], "writerNotes": "x" * 10000})
        self.assertEqual(len(item["writerNotes"]), 10000)

    def test_recheck_catalogue_receipts_country_version_and_text(self):
        item, _ = self.phone.create("k", BRIEF)
        for change, code in (({"reader": {**APPROVED, "version": 2}}, "reader_changed"),
                             ({"ending": {**OFFER, "url": "/buy"}}, "offer_changed"),
                             ({"ending": {**OFFER, "version": 2}}, "offer_changed"),
                             ({"articleMarket": {"country": "GB", "language": "en"}}, "offer_changed")):
            self.refused(409, code, self.phone.save, item["id"], 1, change)
        self.workspace.strategy["editorial_catalog"]["approval_receipts"]["offer"].clear()
        self.refused(409, "offer_changed", self.phone.resolve_review, item["id"], 1)
        self.workspace.strategy["editorial_catalog"]["approval_receipts"]["audience"].clear()
        self.refused(409, "reader_changed", self.phone.resolve_review, item["id"], 1)
        self.assertEqual(self.web.read(item["id"]), item)

    def test_researched_title_changes_preserve_origin_and_review_excludes_personal_text(self):
        initial, _ = self.web.create("k", BRIEF)
        key = initial["id"]
        selected = self.phone.save(key, 1, {"selection": CHOICE})
        self.assertEqual(selected["reviewTitle"], SOURCE["originalTitle"])
        self.assertEqual(selected["selection"], SOURCE)
        self.phone.save(key, 2, {"reviewTitle": "Growing herbs without drilling"})
        snapshot = self.web.resolve_review(key, 3)
        self.assertEqual(snapshot["selection"], SOURCE)
        self.assertEqual(snapshot["writerNotes"], BRIEF["writerNotes"])
        self.assertNotIn("privateNotes", snapshot)
        self.assertNotIn("activeOperations", snapshot)
        self.workspace.choices["idea_1"] = {**SOURCE, "query": "a different query"}
        self.refused(409, "selection_changed", self.phone.resolve_review, key, 3)
        self.web.save(key, 3, {"writerNotes": "New instructions"})
        self.assertEqual(snapshot["writerNotes"], BRIEF["writerNotes"])

    def test_resending_same_selection_preserves_edited_and_cleared_titles(self):
        item, _ = self.phone.create("k", {**BRIEF, "selection": CHOICE})
        key = item["id"]
        updated = self.web.save(key, 1, {"selection": CHOICE, "writerNotes": "Pots only"})
        self.assertEqual(updated["reviewTitle"], BRIEF["reviewTitle"])
        cleared = self.phone.save(key, 2, {"reviewTitle": ""})
        self.assertEqual(self.web.save(key, 3, {"selection": CHOICE}), cleared)
        different = {**CHOICE, "candidateId": "idea_2"}
        self.workspace.choices["idea_2"] = {**SOURCE, **different, "originalTitle": "A new idea"}
        self.assertEqual(self.web.save(key, 3, {"selection": different})["reviewTitle"], "A new idea")

    def test_selection_must_resolve_real_id_and_version_no_client_invented_query(self):
        for bad in ({**CHOICE, "runId": "other"}, {**CHOICE, "resultRevision": 2}, {**CHOICE, "candidateId": "missing"}):
            self.refused(409, "selection_changed", self.phone.create, "k", {"selection": bad})
        self.refused(400, "invalid_brief", self.phone.create, "k", {"selection": SOURCE})
        self.workspace.choices["idea_1"] = {**SOURCE, "originalTitle": "🌿" * 161}
        item, _ = self.phone.create("k", {"selection": CHOICE})
        self.assertEqual(item["reviewTitle"], "")
        self.assertEqual(item["selection"]["originalTitle"], "🌿" * 161)
        fallback = {"candidateId": "description:fixture", "runId": None, "resultRevision": None}
        self.workspace.choices[fallback["candidateId"]] = {**fallback, "originalTitle": "Use pots", "query": None}
        changed = self.web.save(item["id"], 1, {"selection": fallback})
        self.assertIsNone(changed["selection"]["query"])
        self.assertEqual(changed["selection"]["candidateId"], fallback["candidateId"])

    def test_no_extra_control_fields_null_bytes_forged_ids_or_non_integer_revisions(self):
        for data in ({"ownerId": "2"}, {"profileWrite": True}, {"costConfirmed": True},
                     {"reader": {**ONCE, "id": "BUILDER"}}, {"reader": {**APPROVED, "version": True}},
                     {"articleMarket": {**BRIEF["articleMarket"], "publish": True}},
                     {"activeOperations": []}, {"privateNotes": "Hidden\0text"}, {"outline": ["bad\ud800"]}):
            self.refused(400, "invalid_brief", self.web.create, "k", data)
        for key in (None, "key with spaces", "x" * 129):
            self.refused(400, "invalid_key", self.web.create, key, {})
        self.refused(400, "brief_too_large", self.web.create, "k", {"writerNotes": "a" * MAX_BYTES})
        item, _ = self.web.create("k", BRIEF)
        for revision in (True, 1.0, "1", 0, -1, None, 1 << 53):
            self.refused(400, "invalid_revision", self.web.save, item["id"], revision, {})
        self.assertEqual(self.web.read(item["id"]), item)


class ScopedAdapterTests(unittest.TestCase):
    """Exercise the real lock and ORM filter construction with the database fence active."""

    def setUp(self):
        from founder_tools.services import FounderCompanyContext
        from . import article_briefs_store as store
        self.store = store
        self.user = SimpleNamespace(pk=7, is_authenticated=True, is_active=True)
        self.org = SimpleNamespace(pk=11, domain="garden.example")
        self.company = SimpleNamespace(pk=uuid4(), name="Banksia", organization=self.org,
                                       membership_policy=store.VibeRaisingCompany.LEGACY_ACCESS, profile_id=9)
        self.profile = SimpleNamespace(pk=9, user_id=7, role=store.VibeRaisingProfile.ROLE_FOUNDER)
        self.context = FounderCompanyContext(self.profile, self.company, self.org)

        def mock(obj, name, **kwargs):
            return self.enterContext(patch.object(obj, name, **kwargs))

        self.enterContext(patch.object(store.settings, "MY_STARTUP_ARTICLE_ONLY_READER_ENABLED", True))
        self.lock = mock(store.startup_team, "_locked", return_value=nullcontext((None, None)))
        self.workspace = mock(store.membership, "shared_workspace", return_value=None)
        self.active = mock(store.membership, "has_membership", return_value=True)
        self.owner = mock(store.startup_team, "_owner", return_value=7)
        self.profile_get = mock(store.VibeRaisingProfile.objects, "select_for_update").return_value.get
        self.company_get = mock(store.VibeRaisingCompany.objects, "select_for_update").return_value.get
        self.profile_get.return_value = self.profile
        self.company_get.return_value = self.company

    def test_active_shared_member_needs_no_profile_and_removal_or_closure_loses_access(self):
        from dataclasses import replace
        self.workspace.return_value = self.company
        self.owner.return_value = 999
        shared = replace(self.context, profile=None)
        with self.store.locked_briefs(shared, self.user, write=True) as scope:
            self.assertTrue(scope.can_use_one_off)
        self.profile_get.assert_not_called()
        self.company_get.assert_called_once_with(pk=self.company.pk, organization_id=self.org.pk, closed_at__isnull=True)
        self.active.return_value = False
        with self.assertRaises(BriefError), self.store.locked_briefs(shared, self.user):
            self.fail("A removed member retained access")
        self.company_get.side_effect = self.store.VibeRaisingCompany.DoesNotExist
        with self.assertRaises(BriefError), self.store.locked_briefs(shared, self.user):
            self.fail("A closed startup retained access")

    def test_legacy_member_can_write_a_personal_brief_but_cannot_use_a_one_off_reader(self):
        with self.store.locked_briefs(self.context, self.user, write=True) as scope:
            self.assertTrue(scope.can_use_one_off)
        self.profile_get.assert_called_once_with(pk=9, user_id=7, user__is_active=True)
        self.owner.return_value = 88
        with patch.object(self.store.startup_team, "enabled", return_value=True), \
                patch.object(self.store.startup_team, "_rights", return_value={"read", "write_articles"}), \
                self.store.locked_briefs(self.context, self.user, write=True) as scope:
            self.assertFalse(scope.can_use_one_off)
        self.lock.return_value = nullcontext((None, {"frozen": True}))
        self.owner.return_value = 7
        with self.assertRaises(BriefError), self.store.locked_briefs(self.context, self.user, write=True):
            self.fail("A frozen startup remained writable")

    def test_legacy_invitation_cannot_look_up_discovery_through_a_brief(self):
        from dataclasses import replace
        from . import research_history
        self.owner.return_value = 88
        # Even a previously owner-level context must recheck under lock.
        with (
            patch.object(self.store.startup_team, "enabled", return_value=True),
            patch.object(self.store.startup_team, "_rights", return_value={"read", "write_articles"}),
            self.store.locked_briefs(self.context, self.user, write=True) as scope,
            patch.object(research_history, "resolve_selection", return_value=SOURCE) as lookup,
        ):
            self.assertIsNone(scope.resolve_selection(CHOICE))
            lookup.assert_not_called()
        with patch.object(research_history, "research_config") as read:
            self.assertIsNone(research_history.research_run(replace(self.context, role="member"), CHOICE["runId"]))
            read.assert_not_called()

    def test_full_discovery_rights_are_independent_of_one_off_reader_switch(self):
        with (
            patch.object(self.store.settings, "MY_STARTUP_ARTICLE_ONLY_READER_ENABLED", False),
            self.store.locked_briefs(self.context, self.user, write=True) as scope,
            patch("content_factory.research_history.resolve_selection", return_value=SOURCE),
        ):
            self.assertFalse(scope.can_use_one_off)
            self.assertEqual(scope.resolve_selection(CHOICE), SOURCE)

    def test_first_card_description_resolves_exact_id_without_borrowing_a_search(self):
        from . import content_first_article as card
        facts = {"name": "Garden startup", "oneLiner": "Container gardening for renters"}
        topic = card.description_topics(facts, None)[0]
        choice = {"runId": None, "candidateId": topic["id"], "resultRevision": None}
        with (
            self.store.locked_briefs(self.context, self.user, write=True) as scope,
            patch.object(card, "profile_facts", return_value=facts),
            patch.object(card, "audience_for", return_value=None),
            patch("founder_articles.runs.being_written", return_value=[]),
            patch("content_factory.topic_coverage.build_topic_coverage_memory"),
            patch("content_factory.topic_coverage.match_covered_topic", return_value=None) as coverage,
        ):
            self.assertEqual(scope.resolve_selection(choice), {**choice, "originalTitle": topic["title"], "query": None})
            self.assertIsNone(scope.resolve_selection({**choice, "candidateId": "description:unknown"}))
            coverage.return_value = object()
            self.assertIsNone(scope.resolve_selection(choice))

    def test_every_update_scopes_owner_org_company_current_revision_and_active_status(self):
        with self.store.locked_briefs(self.context, self.user, write=True) as scope:
            model = Mock()
            row = SimpleNamespace(pk=uuid4(), revision=1, content={})
            with patch.object(self.store, "PrivateArticleBrief", model):
                rows = model.objects.filter.return_value
                rows.filter.return_value.update.return_value = 1
                scope.replace(row, content={"writerNotes": "Keep it simple"})
                model.objects.filter.assert_called_once_with(owner_id=7, organization_id=11, company_id=self.company.pk)
                rows.filter.assert_called_once_with(pk=row.pk, revision=1, discarded_at__isnull=True)
                self.assertEqual(row.revision, 2)
                rows.filter.return_value.update.return_value = 0
                with self.assertRaises(BriefError) as refused:
                    scope.replace(row, content={})
                self.assertEqual(refused.exception.status, 409)
                self.assertEqual(row.revision, 2)
