"""E6: the server-owned setup state, the same for every startup (D15)."""
import itertools
from unittest.mock import patch
from uuid import uuid4

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from content_factory import founder_journey as journeys
from content_factory import founder_setup_state as setup
from content_factory.founder_journey_contract import FounderContractMismatch, _schema, _validate
from content_factory.founder_journey_testing import (
    ALL_P1_FLAGS_ON, LEGACY_CREATED_AT, _organization, _owner, make_history_free_org, make_named_legacy_org,
    make_new_journey_org,
)

JOURNEY_URL = "/api/v1/my-startup/journey/"


GITHUB_FACTS = ("connected", "no_website", "none", "disconnected", "revoked", "no_repository")


def _validate_setup(body):
    schema = _schema()
    _validate(body, schema["$defs"]["FounderSetupState"], schema["$defs"])


def _fact_combinations():
    articles = [("verified", None), ("working", None), ("fixing", None), ("not_started", None),
                *(("ask", ask) for ask in setup.SETUP_ASK_LABELS), ("ask", "not_an_ask")]
    for github, readers, authors, (page, ask) in itertools.product(
            GITHUB_FACTS + ("unexpected",), (True, False), (True, False), articles):
        facts = {"github": github, "readers": readers, "authors": authors, "articlesPage": page}
        if ask:
            facts.update(articlesPageAsk=ask, askUrl="https://github.com/example/site/pull/7")
        yield facts


class SetupDecisionMatrixTests(SimpleTestCase):
    def test_every_combination_has_exactly_one_current_step_and_at_most_one_ask(self):
        count = 0
        for facts in _fact_combinations():
            count += 1
            with self.subTest(facts=facts):
                body = setup.decide_setup(facts)
                _validate_setup(body)
                states = [step["state"] for step in body["steps"]]
                self.assertEqual([step["id"] for step in body["steps"]], list(setup.STEP_IDS))
                active = [step["id"] for step in body["steps"] if step["state"] not in {"done", "todo"}]
                # Target readers and Authors are optional: never current, done or todo.
                self.assertNotIn(body["current"], setup.OPTIONAL_STEP_IDS)
                self.assertIn(states[1], {"done", "todo"})
                self.assertIn(states[2], {"done", "todo"})
                self.assertEqual(states[1] == "done", facts["readers"] is True)
                self.assertEqual(states[2] == "done", facts["authors"] is True)
                if body["current"] == setup.COMPLETE:
                    self.assertEqual((states[0], states[3]), ("done", "done"))
                    self.assertEqual((body["state"], body["ask"]), ("done", None))
                else:
                    # Exactly one current step: the first required one not done, in the approved order.
                    self.assertEqual(active, [body["current"]])
                    first = next(step["id"] for step in body["steps"]
                                 if step["id"] not in setup.OPTIONAL_STEP_IDS and step["state"] != "done")
                    self.assertEqual(first, body["current"])
                    self.assertEqual(body["state"], states[setup.STEP_IDS.index(body["current"])])
                    after = states[setup.STEP_IDS.index(body["current"]) + 1:]
                    self.assertTrue(all(state in {"done", "todo"} for state in after))
                # At most one ask, and only on the founder's turn.
                self.assertEqual(body["ask"] is not None, body["state"] == "your_turn")
                if body["ask"]:
                    self.assertIn(body["ask"]["id"], setup.SETUP_ASK_LABELS)
                    self.assertTrue(body["ask"]["label"])
        self.assertGreater(count, 300)

    def test_readers_and_authors_never_block(self):
        body = setup.decide_setup({"github": "none", "readers": False, "authors": False, "articlesPage": "not_started"})
        self.assertEqual((body["current"], body["ask"]["id"]), ("github", "connect_github"))
        body = setup.decide_setup({"github": "connected", "readers": False, "authors": True, "articlesPage": "verified"})
        self.assertEqual((body["current"], body["ask"]), ("complete", None))
        self.assertEqual(body["steps"][1], {"id": "readers", "state": "todo"})
        body = setup.decide_setup({"github": "connected", "readers": True, "authors": False, "articlesPage": "not_started"})
        self.assertEqual((body["current"], body["ask"]["id"]), ("articles_page", "set_up_articles_page"))
        self.assertEqual(body["steps"][2], {"id": "authors", "state": "todo"})
        body = setup.decide_setup({"github": "connected", "readers": False, "authors": False, "articlesPage": "verified"})
        self.assertEqual(body["current"], "complete")
        self.assertEqual([step["state"] for step in body["steps"]], ["done", "todo", "todo", "done"])
        # The asks stay in the closed list: older clients and the schema still name them.
        self.assertIn("describe_customer", setup.SETUP_ASK_LABELS)
        self.assertIn("add_authors", setup.SETUP_ASK_LABELS)
        body = setup.decide_setup({"github": "connected", "readers": True, "authors": True, "articlesPage": "fixing"})
        self.assertEqual((body["current"], body["state"], body["ask"]), ("articles_page", "fixing", None))

    def test_an_operation_ask_keeps_its_https_link_only(self):
        facts = {"github": "connected", "readers": True, "authors": True, "articlesPage": "ask",
                 "articlesPageAsk": "deploy_site", "askUrl": "http://insecure.example/pr"}
        self.assertIsNone(setup.decide_setup(facts)["ask"]["url"])
        facts["askUrl"] = "https://github.com/example/site/pull/7"
        self.assertEqual(setup.decide_setup(facts)["ask"]["url"], facts["askUrl"])

    def test_the_schema_rejects_two_current_steps_or_an_unknown_ask(self):
        body = setup.decide_setup({"github": "none", "readers": True, "authors": True, "articlesPage": "verified"})
        broken = {**body, "ask": {**body["ask"], "id": "merge_pr"}}
        with self.assertRaises(FounderContractMismatch):
            _validate_setup(broken)
        reordered = {**body, "steps": list(reversed(body["steps"]))}
        with self.assertRaises(FounderContractMismatch):
            _validate_setup(reordered)

    def test_requested_only_on_an_explicit_value(self):
        self.assertTrue(setup.requested("1"))
        for value in (None, "", "0", "no", "setup"):
            self.assertFalse(setup.requested(value))


def _approve_audience(config):
    from content_factory.editorial_catalog import approve_catalog, review_payload, update_catalog
    strategy = update_catalog(dict(config.pillar_strategy or {}), {
        "expected_editorial_catalog_version": 0,
        "audience_options": [{"id": "BUILDER", "reader_task": "Show tested work", "allow_no_offer": True}]})
    review = review_payload(strategy)
    strategy = approve_catalog(strategy, {"expected_editorial_catalog_version": review["editorial_catalog_version"],
                                          "entries": review["review_entries"]}, actor_id="1", approved_at=timezone.now())
    config.pillar_strategy = strategy
    config.save(update_fields=["pillar_strategy", "updated_at"])


def _name_authors(organization):
    from startup_updates.models import StartupProfile
    StartupProfile.objects.update_or_create(organization=organization, defaults={"founder_names": ["Ada Founder"]})


def _connect(organization, *, state="connected", repo="example/site", verified=False):
    from content_factory.website_models import WebsiteConnection, WebsiteConnectionTarget
    connection = WebsiteConnection.objects.create(organization=organization, github_repo=repo, installation_id="1",
                                                  branch="main", state=state)
    if verified:
        WebsiteConnectionTarget.objects.create(connection=connection, target_key="articles",
                                               generation=connection.generation, verified_at=timezone.now())
    return connection


GITHUB_SHAPES = ("none", "revoked", "no_repository", "connected", "verified", "ready")


def _shape(organization, github):
    if github == "revoked":
        _connect(organization, state="revoked")
    elif github == "no_repository":
        _connect(organization, repo="")
    elif github == "connected":
        _connect(organization)
    elif github == "verified":                  # Set up the older way.
        _connect(organization, verified=True)
    elif github == "ready":
        from website_adapter.models import WebsiteSetup
        WebsiteSetup.objects.create(connection=_connect(organization), method_version=1)


@override_settings(**ALL_P1_FLAGS_ON)
class SetupStateTests(TestCase):
    """Every combination of stored facts returns one current step and at most one ask, however old the startup is."""

    def build(self, startup, github, readers, authors):
        built = make_history_free_org() if startup == "older" else make_new_journey_org()
        _shape(built.organization, github)
        if readers:
            built.config.refresh_from_db()
            _approve_audience(built.config)
        if authors:
            _name_authors(built.organization)
        built.config.refresh_from_db()
        return built

    def journey(self, built, **kwargs):
        from django.core.cache import cache
        cache.clear()
        return journeys.project_founder_journey(built.organization, user=built.owner, company=built.company, **kwargs)

    def test_every_stored_combination_for_an_older_and_a_new_startup(self):
        for startup, github, readers, authors in itertools.product(("older", "new"), GITHUB_SHAPES,
                                                                   (True, False), (True, False)):
            with self.subTest(startup=startup, github=github, readers=readers, authors=authors):
                built = self.build(startup, github, readers, authors)
                body = self.journey(built, include_setup=True)
                self.assertEqual(body["cohort"], "new_journey")
                state = body["setup"]
                _validate_setup(state)
                active = [step["id"] for step in state["steps"] if step["state"] not in {"done", "todo"}]
                self.assertEqual(active, [] if state["current"] == setup.COMPLETE else [state["current"]])
                self.assertEqual(state["ask"] is not None, state["state"] == "your_turn")
                expected_github = {"none": "connect_github", "revoked": "authorize_github",
                                   "no_repository": "choose_repository"}.get(github)
                # Target readers and Authors are optional: never current, done or todo.
                self.assertEqual(state["steps"][1]["state"], "done" if readers else "todo")
                self.assertEqual(state["steps"][2]["state"], "done" if authors else "todo")
                if expected_github:
                    self.assertEqual((state["current"], state["ask"]["id"]), ("github", expected_github))
                elif github == "ready":
                    self.assertEqual((state["current"], state["ask"]), (setup.COMPLETE, None))
                else:                           # One press gets it ready, also where the older setup had found a place.
                    self.assertEqual((state["current"], state["ask"]["id"]), ("articles_page", "set_up_articles_page"))
                # The same facts give the same state.
                self.assertEqual(state, setup.setup_state(built.organization))

    def test_a_domainless_startup_is_asked_for_its_website(self):
        org, config = _organization(f"x-{uuid4().hex[:6]}.invalid", "No site", created_at=LEGACY_CREATED_AT)
        owner, company = _owner(org)
        body = journeys.project_founder_journey(org, user=owner, company=company, include_setup=True)
        self.assertEqual((body["setup"]["current"], body["setup"]["ask"]["id"]), ("github", "add_website"))

    def test_the_setup_comes_only_when_asked_for(self):
        for built in (make_named_legacy_org("talathrive"), make_new_journey_org()):
            self.assertNotIn("setup", self.journey(built))

    def test_whatever_an_older_setup_left_behind_one_press_gets_it_ready(self):
        from workflow_runs.models import ContentFactoryRun
        built = self.build("older", "connected", True, True)
        run = ContentFactoryRun.objects.create(run_id=f"setup-{uuid4().hex[:10]}", workflow="article_system_setup",
                                               domain=built.organization.domain, organization=built.organization)
        waiting = {"failure_class": "needs_user", "user_action": {"id": "merge_pr"}, "pr_url": "https://github.com/example/site/pull/9"}
        for status, result in (("running", {}), ("blocked", waiting), ("failed", {"error_code": "SOMETHING_OURS"}),
                               ("cancelled", {"cancellation_reason": "system_stop", "cancelled_by": "staff"})):
            with self.subTest(status=status):
                ContentFactoryRun.objects.filter(pk=run.pk).update(status=status, result=result)
                state = self.journey(built, include_setup=True)["setup"]
                self.assertEqual((state["current"], state["state"], state["ask"]["id"]),
                                 ("articles_page", "your_turn", "set_up_articles_page"))


@override_settings(**ALL_P1_FLAGS_ON)
class SetupStateEndpointTests(TestCase):
    def setUp(self):
        patcher = patch("founder_tools.services.reconcile_user_slack_id_from_email")
        patcher.start()
        self.addCleanup(patcher.stop)

    def get(self, built, **params):
        client = APIClient()
        client.force_authenticate(user=built.owner)
        return client.get(JOURNEY_URL, {"company_id": str(built.company.pk), **params})

    def test_setup_only_when_asked_for(self):
        for built in (make_named_legacy_org("vyavos"), make_new_journey_org()):
            with self.subTest(domain=built.organization.domain):
                plain = self.get(built)
                asked = self.get(built, setup="1")
                self.assertEqual((plain.status_code, asked.status_code), (200, 200))
                self.assertNotIn("setup", plain.data)
                self.assertIn(asked.data["setup"]["current"], setup.STEP_IDS + (setup.COMPLETE,))
                self.assertNotEqual(plain["ETag"], asked["ETag"])
                again = APIClient()
                again.force_authenticate(user=built.owner)
                cached = again.get(JOURNEY_URL, {"company_id": str(built.company.pk), "setup": "1"},
                                   HTTP_IF_NONE_MATCH=asked["ETag"])
                self.assertEqual(cached.status_code, 304)
