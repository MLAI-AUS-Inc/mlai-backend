"""Who wrote a Pulse update and who is on the team, without database access."""
from types import SimpleNamespace as Obj
from unittest.mock import MagicMock, patch
from uuid import UUID

from django.test import SimpleTestCase

from community_chat.startups import people


def user(pk, first, last="", avatar="https://cdn.example/a.png"):
    return {"pk": pk, "first_name": first, "last_name": last, "avatar_url": avatar,
            "community_chat_profile_id": UUID(int=pk)}


class AttachPeopleTests(SimpleTestCase):
    def run_attach(self, rows, *, approvals=(), companies=(), members=(), users=(), legacy_owner=None, published=True):
        model = MagicMock()
        model.objects.filter.return_value.values.return_value = list(users)
        with patch.object(people.MonthlyUpdateApproval, "objects") as approval, \
                patch.object(people.VibeRaisingCompany, "objects") as company, \
                patch.object(people.StartupMembership, "objects") as membership, \
                patch.object(people, "get_user_model", return_value=model), \
                patch.object(people, "_legacy_owner", return_value=legacy_owner) as legacy, \
                patch.object(people, "_pubkeys", return_value={1: "a" * 64}):
            approval.filter.return_value.values_list.return_value = list(approvals)
            company.filter.return_value.values_list.return_value = list(companies)
            membership.filter.return_value.order_by.return_value.values_list.return_value = list(members)
            values = people.attach_people(rows, [{} for _row in rows], published=published)
        return values, model, legacy

    def test_approver_wrote_it_and_the_rest_of_the_team_follows_in_join_order(self):
        row = Obj(organization_id=7, published_revision_id=31, current_revision_id=40, organization=Obj(pk=7))
        [value], model, _legacy = self.run_attach([row], approvals=[(31, 2)], companies=[(7, "c7")],
            members=[("c7", 1), ("c7", 2), ("c7", 3)],
            users=[user(1, "Priya", "Nair"), user(2, "Tom", "Lee", avatar="http://insecure"), user(3, "Ana", "Silva")])
        self.assertEqual(value["writtenBy"], {"name": "Tom Lee", "avatarUrl": None,
            "profileId": str(UUID(int=2)), "pubkey": None, "founder": False})
        self.assertEqual([(person["name"], person["founder"]) for person in value["team"]],
            [("Priya Nair", True), ("Ana Silva", False)])
        model.objects.filter.assert_called_once()
        self.assertTrue(model.objects.filter.call_args.kwargs["is_active"])

    def test_older_publication_without_approval_falls_back_to_the_founder(self):
        row = Obj(organization_id=7, published_revision_id=31, current_revision_id=31, organization=Obj(pk=7))
        [value], _model, _legacy = self.run_attach([row], companies=[(7, "c7")], members=[("c7", 1), ("c7", 3)],
            users=[user(1, "Priya", "Nair"), user(3, "Ana", "Silva")])
        self.assertEqual(value["writtenBy"]["name"], "Priya Nair")
        self.assertEqual(value["writtenBy"]["pubkey"], "a" * 64)
        self.assertTrue(value["writtenBy"]["founder"])
        self.assertEqual([person["name"] for person in value["team"]], ["Ana Silva"])

    def test_an_inactive_approver_is_replaced_by_the_founder(self):
        row = Obj(organization_id=7, published_revision_id=31, current_revision_id=31, organization=Obj(pk=7))
        [value], _model, _legacy = self.run_attach([row], approvals=[(31, 9)], companies=[(7, "c7")],
            members=[("c7", 1)], users=[user(1, "Priya", "Nair")])
        self.assertEqual(value["writtenBy"]["name"], "Priya Nair")
        self.assertEqual(value["team"], [])

    def test_legacy_startup_without_a_shared_workspace_shows_its_owner_alone(self):
        row = Obj(organization_id=8, published_revision_id=50, current_revision_id=50, organization=Obj(pk=8))
        [value], _model, legacy = self.run_attach([row], legacy_owner=4, users=[user(4, "Dev", "Patel")])
        legacy.assert_called_once_with(row.organization)
        self.assertEqual(value["writtenBy"]["name"], "Dev Patel")
        self.assertEqual(value["team"], [])

    def test_no_known_person_leaves_written_by_empty(self):
        row = Obj(organization_id=8, published_revision_id=50, current_revision_id=50, organization=Obj(pk=8))
        [value], _model, _legacy = self.run_attach([row])
        self.assertEqual(value, {"writtenBy": None, "team": []})

    def test_draft_previews_read_the_working_revision(self):
        row = Obj(organization_id=7, published_revision_id=31, current_revision_id=40, organization=Obj(pk=7))
        [value], _model, _legacy = self.run_attach([row], approvals=[(40, 3)], companies=[(7, "c7")],
            members=[("c7", 1), ("c7", 3)], users=[user(1, "Priya"), user(3, "Ana")], published=False)
        self.assertEqual(value["writtenBy"]["name"], "Ana")

    def test_blank_names_use_a_safe_fallback_and_no_email_leaves(self):
        row = Obj(organization_id=7, published_revision_id=31, current_revision_id=31, organization=Obj(pk=7))
        [value], _model, _legacy = self.run_attach([row], companies=[(7, "c7")], members=[("c7", 1)],
            users=[user(1, "", "")])
        self.assertEqual(value["writtenBy"]["name"], people.MEMBER_FALLBACK)
        self.assertEqual(set(value["writtenBy"]), {"name", "avatarUrl", "profileId", "pubkey", "founder"})

    def test_team_is_capped(self):
        row = Obj(organization_id=7, published_revision_id=31, current_revision_id=31, organization=Obj(pk=7))
        ids = list(range(1, people.TEAM_LIMIT + 5))
        [value], _model, _legacy = self.run_attach([row], companies=[(7, "c7")],
            members=[("c7", pk) for pk in ids], users=[user(pk, f"P{pk}") for pk in ids])
        self.assertEqual(len(value["team"]), people.TEAM_LIMIT)

    def test_empty_input_makes_no_queries(self):
        with patch.object(people.MonthlyUpdateApproval, "objects") as approval:
            self.assertEqual(people.attach_people([], []), [])
        approval.filter.assert_not_called()


class PubkeyTests(SimpleTestCase):
    def test_newest_verified_key_wins_per_person(self):
        with patch.object(people.CommunityChatDevice, "objects") as devices:
            devices.filter.return_value.order_by.return_value.values_list.return_value = [
                (1, "new"), (1, "old"), (2, "only")]
            self.assertEqual(people._pubkeys([1, 2]), {1: "new", 2: "only"})
        self.assertTrue(devices.filter.call_args.kwargs["revoked_at__isnull"])
        self.assertEqual(devices.filter.call_args.kwargs["status"], people.DeviceBindingStatus.VERIFIED)
