"""Badge readers: the member profile projection and the admin report cohort.

DB-backed (SQLite lane). The catalogue has no private or tiered badge yet, so
tests patch the cached catalogue entry for the duration of one test.
"""

from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from community_chat.admin_member_progress_data import load_people, local_day
from community_chat.models import AccountDeletionRequest, CommunityChatDevice, DeviceBindingStatus
from community_chat.volunteer.badges.catalogue import badge_catalogue
from community_chat.volunteer.models import VolunteerMemberState, VolunteerSourceReceipt
from community_chat.volunteer.profile_progression import profile_progressions

COMMUNITY = "badge-reader-tests"
FLAGS = dict(
    COMMUNITY_CHAT_VOLUNTEER_COMMUNITY=COMMUNITY,
    COMMUNITY_CHAT_VOLUNTEER_ENABLED=True,
    COMMUNITY_CHAT_VOLUNTEER_ONE_RECORD_ENABLED=True,
    COMMUNITY_CHAT_VOLUNTEER_PROFILE_CONTRIBUTIONS_ENABLED=True,
)


def receipt(user, key, kind, status="awarded", **metadata):
    return VolunteerSourceReceipt.objects.create(
        community=COMMUNITY, actor=user, source_key=key, origin="volunteer_badges", kind=kind,
        status=status, metadata=metadata, occurred_at=timezone.now(),
    )


def grant(user, badge, **metadata):
    metadata.setdefault("badge_id", badge)
    metadata.setdefault("public_reason", "Helped at a community event.")
    return receipt(user, f"volunteer-badge:{user.pk}:{badge}", "badge_grant", **metadata)


def tier(user, badge, threshold, **metadata):
    return receipt(user, f"volunteer-badge-tier:{user.pk}:{badge}:{threshold}", "badge_tier",
                   badge_id=badge, threshold=threshold, **metadata)


def publish(user):
    return receipt(user, f"volunteer-profile:{user.pk}", "profile_publication", status="published")


@override_settings(**FLAGS)
class ProfileProgressionTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.member = users.create_user(email="reader-member@example.test")
        self.other = users.create_user(email="reader-other@example.test")
        self.admin = users.create_user(email="reader-admin@example.test", is_superuser=True)
        self.users = {self.member.pk: self.member}

    def badges(self, viewer):
        return profile_progressions(self.users, viewer=viewer).get(self.member.pk, {}).get("badges")

    def device(self, user, key, **changes):
        device = dict(status=DeviceBindingStatus.VERIFIED, verified_at=timezone.now())
        return CommunityChatDevice.objects.create(user=user, public_key=key * 64, **(device | changes))

    def test_prevalence_counts_distinct_other_accounts_and_public_grants(self):
        self.device(self.member, "a")
        self.device(self.other, "b")
        self.device(self.other, "c")
        self.device(self.admin, "d")
        for badge in ("event.lead", "build.qa", "content.teach"):
            grant(self.member, badge)

        grant(self.other, "event.lead")
        receipt(self.other, "second-evidence", "badge_grant", badge_id="event.lead", public_reason="Led.")
        tier(self.other, "event.lead", 5)
        grant(self.admin, "event.lead", member_visibility="hidden")
        grant(self.other, "build.qa")
        grant(self.admin, "build.qa", member_visibility="shown")
        grant(self.other, "content.teach", public_reason=" ")
        grant(self.admin, "content.teach", status="revoked")
        VolunteerSourceReceipt.objects.create(
            community="another-community", actor=self.admin, source_key="unrelated",
            origin="volunteer_badges", kind="badge_grant", status="awarded",
            occurred_at=timezone.now(), metadata={"badge_id": "event.lead", "public_reason": "Led."},
        )

        with patch.dict(badge_catalogue()["build.qa"], private=True):
            values = {badge["id"]: badge["public_prevalence"] for badge in self.badges(self.member)}

        self.assertEqual(values, {"event.lead": 0.5, "build.qa": 0.5, "content.teach": 0})

    def test_prevalence_uses_current_public_devices_and_can_be_unavailable(self):
        self.device(self.member, "a")
        self.device(self.other, "b", status=DeviceBindingStatus.REVOKED)
        self.device(self.admin, "c")
        AccountDeletionRequest.objects.create(
            user=self.admin, scope=AccountDeletionRequest.Scope.CHAT, policy_version="test",
        )
        for user in (self.member, self.other, self.admin):
            grant(user, "event.lead")

        self.assertNotIn("public_prevalence", self.badges(self.member)[0])
        inactive = get_user_model().objects.create_user(email="reader-inactive@example.test")
        inactive.is_active = False
        inactive.save(update_fields=["is_active"])
        self.device(inactive, "d")
        grant(inactive, "event.lead")
        peer = get_user_model().objects.create_user(email="reader-peer@example.test")
        self.device(peer, "e")
        self.assertEqual(self.badges(self.member)[0]["public_prevalence"], 0)

    def test_a_badge_holder_without_state_or_publication_shows_badges_and_a_null_rank(self):
        grant(self.member, "event.crew", awarded_on="2026-10-02")
        result = profile_progressions(self.users, viewer=self.other)[self.member.pk]
        self.assertIsNone(result["rank"])
        self.assertIsNone(result["contribution_roo"])
        self.assertEqual([badge["id"] for badge in result["badges"]], ["event.crew"])
        badge = result["badges"][0]
        self.assertEqual(badge["awarded_on"], "2026-10-02")
        self.assertIsNone(badge["next_tier"])
        self.assertNotIn("private", badge)
        self.assertNotIn("hidden", badge)

    def test_an_unpublished_member_with_state_and_no_badges_is_omitted(self):
        VolunteerMemberState.objects.create(
            community=COMMUNITY, user=self.member, historical_ledger_cutoff=0, historical_microroo=0,
        )
        self.assertEqual(profile_progressions(self.users, viewer=self.other), {})

    def test_contribution_total_runs_only_for_published_members(self):
        published = get_user_model().objects.create_user(email="reader-published@example.test")
        for user in (self.member, published):
            VolunteerMemberState.objects.create(
                community=COMMUNITY, user=user, historical_ledger_cutoff=0, historical_microroo=0,
            )
            grant(user, "event.crew")
        publish(published)
        users = {self.member.pk: self.member, published.pk: published}
        with patch("community_chat.volunteer.services.contribution_total", return_value=5_000_000) as total:
            result = profile_progressions(users, viewer=self.other)
        self.assertEqual([call.args[0] for call in total.call_args_list], [published])
        self.assertIsNotNone(result[published.pk]["rank"])
        self.assertIsNone(result[self.member.pk]["rank"])
        self.assertEqual(len(result[self.member.pk]["badges"]), 1)

    def test_private_and_hidden_badges_depend_on_the_viewer(self):
        grant(self.member, "event.crew")
        grant(self.member, "event.lead", member_visibility="hidden")
        grant(self.member, "build.bug", member_visibility="shown")
        grant(self.member, "build.qa")
        private = {"event.crew": True, "build.bug": True}
        with patch.dict(badge_catalogue()["event.crew"], private=True), \
                patch.dict(badge_catalogue()["build.bug"], private=True):
            others = self.badges(self.other)
            anonymous = self.badges(None)
            own = self.badges(self.member)
            admin = self.badges(self.admin)
        self.assertEqual(sorted(badge["id"] for badge in others), ["build.bug", "build.qa"])
        self.assertEqual(anonymous, others)
        self.assertEqual(sorted(badge["id"] for badge in admin), ["build.bug", "build.qa", "event.crew", "event.lead"])
        # ``hidden`` on the owner's view means "other members cannot see it now":
        # the badge they hid and the private badge they have not shown (B11, the apps' toggle).
        flags = {badge["id"]: (badge["private"], badge["hidden"]) for badge in own}
        self.assertEqual(flags, {
            key: (private.get(key, False), key in ("event.lead", "event.crew"))
            for key in ("event.crew", "event.lead", "build.bug", "build.qa")
        })

    def test_a_member_whose_only_badges_are_hidden_is_omitted_for_others(self):
        grant(self.member, "event.lead", member_visibility="hidden")
        self.assertEqual(profile_progressions(self.users, viewer=self.other), {})
        self.assertEqual(len(self.badges(self.member)), 1)

    def test_engine_tiers_give_the_top_threshold_and_next_tier(self):
        grant(self.member, "event.crew", source="auto", awarded_on="2026-10-02")
        tier(self.member, "event.crew", 5)
        tier(self.member, "event.crew", 10)
        tier(self.member, "event.crew", 25, status="revoked")
        with patch.dict(badge_catalogue()["event.crew"], tiers=[5, 10, 25]):
            badge = self.badges(self.other)[0]
        self.assertEqual(
            (badge["earn_count"], badge["earn_count_status"], badge["next_tier"]), (10, "at_least", 25),
        )

    def test_revoked_and_reasonless_grants_never_show(self):
        grant(self.member, "event.crew", status="revoked")
        grant(self.member, "event.lead", public_reason=" ")
        self.assertEqual(profile_progressions(self.users, viewer=self.member), {})

    def test_the_flag_still_hides_everything(self):
        grant(self.member, "event.crew")
        with override_settings(COMMUNITY_CHAT_VOLUNTEER_PROFILE_CONTRIBUTIONS_ENABLED=False):
            self.assertEqual(profile_progressions(self.users, viewer=self.member), {})


@override_settings(COMMUNITY_CHAT_VOLUNTEER_COMMUNITY=COMMUNITY)
class AdminReportCohortTests(TestCase):
    def setUp(self):
        self.founder = get_user_model().objects.create_user(
            email="reader-founder@example.test", slack_id="UREADERF1", first_name="Founder",
        )
        self.now = timezone.now() + timedelta(minutes=1)

    def people(self):
        today = local_day(self.now)
        return {person.account_id: person for person in load_people(today - timedelta(days=29), today, self.now,
                                                                       include_regions=False)}

    def test_a_badge_only_founder_appears_with_their_badges(self):
        self.assertEqual(self.people(), {})
        grant(self.founder, "event.crew", source="auto", awarded_on="2026-10-02")
        grant(self.founder, "build.bug")
        person = self.people()[self.founder.pk]
        self.assertFalse(person.published)
        self.assertFalse(person.has_wallet_earnings)
        collection = {badge["id"]: badge for badge in person.badge_collection}
        self.assertEqual(set(collection), {"event.crew", "build.bug"})
        self.assertEqual((collection["event.crew"]["source"], collection["build.bug"]["source"]), ("auto", "import"))
        self.assertFalse(collection["event.crew"]["private"])
        self.assertEqual(collection["event.crew"]["category"], "events")

    def test_revoked_grants_do_not_bring_a_founder_into_the_cohort(self):
        grant(self.founder, "event.crew", status="revoked")
        self.assertEqual(self.people(), {})

    def test_invalid_or_future_grants_alone_do_not_add_a_roster_member(self):
        grant(self.founder, "event.crew", public_reason=" ")
        grant(self.founder, "absent.catalogue.id")
        next_day = grant(self.founder, "event.lead")
        VolunteerSourceReceipt.objects.filter(pk=next_day.pk).update(occurred_at=self.now + timedelta(days=1))
        self.assertEqual(self.people(), {})

    def test_dated_tier_rows_become_activity(self):
        day = local_day(timezone.now()).isoformat()
        grant(self.founder, "event.crew", source="auto", awarded_on=day)
        tier(self.founder, "event.crew", 5, awarded_on=day)
        tier(self.founder, "event.crew", 10)
        activity = [item for item in self.people()[self.founder.pk].activity if item.kind == "badge_tier"]
        self.assertEqual([(item.identity, item.label, item.track) for item in activity],
                         [("event.crew:5", "Folding Chair Union · 5", "events")])

    def test_community_badges_map_to_the_community_category(self):
        grant(self.founder, "care.access")
        grant(self.founder, "mentor.session")
        categories = {badge["category"] for badge in self.people()[self.founder.pk].badge_collection}
        self.assertEqual(categories, {"community"})
