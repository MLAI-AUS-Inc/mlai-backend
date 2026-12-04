"""Judging live pitches: organisers make judges, edit criteria; judges score their rooms."""
import datetime
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from rest_framework.test import APIClient

from core.models import Hackathon
from .judging import DEFAULT_CRITERIA, clean_scores, rank, summarise, weighted
from .models import (
    GenericHackathonJudge,
    GenericHackathonJudgingCriterion,
    GenericHackathonPitchRoom,
    GenericHackathonScore,
    GenericHackathonTeam,
)


User = get_user_model()
SLUG = "kindness"
BASE = f"/api/v1/hackathons/{SLUG}/app"
START = datetime.datetime(2026, 12, 5, 4, 0, tzinfo=datetime.timezone.utc)


def crit(id, points):
    return SimpleNamespace(id=id, label=f"C{id}", points=points)


class JudgingRulesTests(SimpleTestCase):
    def test_defaults_match_the_semi_final_rubric(self):
        self.assertEqual([label for label, _, _ in DEFAULT_CRITERIA], [
            "Innovation", "Usefulness", "Viability", "Technical", "Business", "Sustainability",
        ])
        self.assertEqual(sum(points for *_, points in DEFAULT_CRITERIA), 50)

    def test_clean_scores_needs_every_criterion_in_range(self):
        criteria = [crit(1, 10), crit(2, 5)]
        self.assertEqual(clean_scores({"1": 5, "2": "0"}, criteria), ({"1": 5, "2": 0}, None))
        self.assertIsNotNone(clean_scores({"1": 5}, criteria)[1])
        self.assertIsNotNone(clean_scores({"1": 6, "2": 1}, criteria)[1])
        self.assertIsNotNone(clean_scores({"1": True, "2": 1}, criteria)[1])
        self.assertIsNotNone(clean_scores({"1": 2.5, "2": 1}, criteria)[1])
        self.assertIsNotNone(clean_scores([], criteria)[1])

    def test_weighting(self):
        criteria = [crit(1, 10), crit(2, 5)]
        self.assertEqual(weighted({"1": 5, "2": 5}, criteria), 15)
        self.assertEqual(weighted({"1": 3, "2": 1}, criteria), 7)

    def test_summary_skips_recused_and_ranks_with_ties(self):
        criteria = [crit(1, 10), crit(2, 10)]
        a = summarise([
            {"scores": {"1": 5, "2": 5}}, {"scores": {"1": 3, "2": 3}}, {"scores": {}, "recused": True},
        ], criteria)
        self.assertEqual((a["judge_count"], a["recused_count"], a["average_total"]), (2, 1, 16))
        self.assertEqual(a["averages"], {"1": 4, "2": 4})
        b = summarise([{"scores": {"1": 4, "2": 4}}], criteria)
        none = summarise([], criteria)
        self.assertIsNone(none["average_total"])
        ranked = rank([
            {"team_name": "Zed", **none}, {"team_name": "B", **b}, {"team_name": "A", **a},
        ])
        self.assertEqual([(r["team_name"], r["rank"]) for r in ranked], [("A", 1), ("B", 1), ("Zed", None)])

    def test_removed_criteria_stop_counting(self):
        self.assertEqual(summarise([{"scores": {"1": 5, "9": 5}}], [crit(1, 10)])["average_total"], 10)


class JudgingSetup(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.hackathon = Hackathon.objects.create(
            name="Hacks of Kindness", slug=SLUG, description="", start_date="2026-12-04", end_date="2026-12-05",
        )
        self.staff = User.objects.create_user(email="staff@example.com", is_staff=True)
        self.judge_user = User.objects.create_user(email="Judge@Example.com")
        self.other = User.objects.create_user(email="other@example.com")
        self.room_a = GenericHackathonPitchRoom.objects.create(
            hackathon=self.hackathon, name="Room A", url="https://zoom.us/j/1", location="sydney", order=0,
        )
        self.room_b = GenericHackathonPitchRoom.objects.create(
            hackathon=self.hackathon, name="Room B", url="https://zoom.us/j/2", location="virtual", order=1,
        )
        self.team_a = self._team("Alpha", self.room_a, 1)
        self.team_a2 = self._team("Alpha Two", self.room_a, 2)
        self.team_b = self._team("Bravo", self.room_b, 1)

    def _team(self, name, room, order):
        team = GenericHackathonTeam.objects.create(
            hackathon=self.hackathon, team_name=name, pitch_room=room,
            pitch_at=START + datetime.timedelta(minutes=10 * order), pitch_order=order,
        )
        team.members.add(User.objects.create_user(email=f"{name.replace(' ', '').lower()}@example.com"))
        return team

    def as_user(self, user):
        self.client.force_authenticate(user)

    def make_judge(self, email="judge@example.com", room_ids=None):
        self.as_user(self.staff)
        body = {"email": email}
        if room_ids is not None:
            body["room_ids"] = room_ids
        return self.client.post(f"{BASE}/staff/judges/", body, format="json")

    def criteria(self):
        self.as_user(self.staff)
        return self.client.get(f"{BASE}/staff/judging/criteria/").data["criteria"]

    def full_scores(self, value=4):
        return {c["key"]: value for c in self.criteria()}

    def score(self, team, scores=None, user=None, **extra):
        scores = scores if scores is not None else self.full_scores()
        self.as_user(user or self.judge_user)
        return self.client.put(f"{BASE}/judge/scores/{team.id}/", {"scores": scores, **extra}, format="json")


class KindnessJudgingApiTests(JudgingSetup):
    def test_staff_only_endpoints(self):
        self.as_user(self.judge_user)
        for path in ("staff/judges/", "staff/scores/", "staff/judging/criteria/"):
            self.assertEqual(self.client.get(f"{BASE}/{path}").status_code, 403)
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(f"{BASE}/judge/").status_code, 401)

    def test_make_any_signed_up_person_a_judge_by_email(self):
        response = self.make_judge(room_ids=[self.room_a.id])
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["judge"]["room_ids"], [self.room_a.id])
        self.assertEqual(self.make_judge().status_code, 200)  # already a judge
        self.assertEqual(GenericHackathonJudge.objects.count(), 1)
        self.assertEqual(self.make_judge("nobody@example.com").status_code, 404)
        self.assertNotIn("link_token", response.data["judge"])
        self.assertFalse(response.data["judge"]["has_link"])
        self.as_user(self.judge_user)
        self.assertTrue(self.client.get(f"{BASE}/me/").data["is_judge"])
        self.as_user(self.other)
        self.assertFalse(self.client.get(f"{BASE}/me/").data["is_judge"])

    def test_non_judges_cannot_see_or_score(self):
        self.as_user(self.other)
        self.assertEqual(self.client.get(f"{BASE}/judge/").status_code, 403)
        self.make_judge()
        self.assertEqual(self.score(self.team_a, {"x": 1}, user=self.other).status_code, 403)

    def test_judge_sees_only_their_rooms(self):
        self.make_judge(room_ids=[self.room_a.id])
        self.as_user(self.judge_user)
        data = self.client.get(f"{BASE}/judge/").data
        self.assertEqual([room["name"] for room in data["rooms"]], ["Room A"])
        self.assertEqual([t["team_name"] for t in data["rooms"][0]["teams"]], ["Alpha", "Alpha Two"])
        self.assertEqual(data["rooms"][0]["url"], "https://zoom.us/j/1")
        self.assertEqual(len(data["criteria"]), 6)
        self.assertEqual(data["max_total"], 50)
        self.assertEqual(self.score(self.team_b).status_code, 404)

    def test_scoring_saves_and_updates(self):
        self.make_judge(room_ids=[self.room_a.id])
        bad = self.score(self.team_a, {"x": 1})
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(self.score(self.team_a, comment="Strong demo").status_code, 200)
        self.assertEqual(self.score(self.team_a, self.full_scores(5)).status_code, 200)
        saved = GenericHackathonScore.objects.get()
        self.assertEqual(set(saved.scores.values()), {5})
        self.assertEqual(saved.comment, "")
        self.as_user(self.judge_user)
        team = self.client.get(f"{BASE}/judge/").data["rooms"][0]["teams"][0]
        self.assertTrue(team["score"]["complete"])

    def test_recused_needs_no_scores_and_is_left_out(self):
        self.make_judge(room_ids=[self.room_a.id])
        response = self.score(self.team_a, {}, recused=True)
        self.assertEqual(response.status_code, 200)
        self.as_user(self.staff)
        row = next(t for t in self.client.get(f"{BASE}/staff/scores/").data["teams"] if t["id"] == self.team_a.id)
        self.assertEqual((row["judge_count"], row["recused_count"], row["average_total"]), (0, 1, None))

    def test_ranking_for_organisers(self):
        second = User.objects.create_user(email="second@example.com")
        self.make_judge(room_ids=[self.room_a.id, self.room_b.id])
        self.make_judge("second@example.com", room_ids=[self.room_a.id])
        self.score(self.team_a, self.full_scores(5))
        self.score(self.team_a, self.full_scores(3), user=second)
        self.score(self.team_b, self.full_scores(5))
        self.score(self.team_a2, self.full_scores(1))
        self.as_user(self.staff)
        data = self.client.get(f"{BASE}/staff/scores/").data
        self.assertEqual(data["max_total"], 50)
        ranked = [(t["team_name"], t["rank"], t["average_total"]) for t in data["teams"]]
        self.assertEqual(ranked, [("Bravo", 1, 50), ("Alpha", 2, 40), ("Alpha Two", 3, 10)])
        alpha = data["teams"][1]
        self.assertEqual(sorted(s["total"] for s in alpha["scores"]), [30, 50])
        self.assertEqual(alpha["judge_count"], 2)

    def test_organisers_set_rooms_and_remove_judges(self):
        judge_id = self.make_judge().data["judge"]["id"]
        url = f"{BASE}/staff/judges/{judge_id}/"
        self.as_user(self.staff)
        self.assertEqual(self.client.put(url, {"room_ids": [self.room_b.id]}, format="json").data["judge"]["room_ids"], [self.room_b.id])
        self.assertEqual(self.client.put(url, {"room_ids": [99999]}, format="json").status_code, 400)
        self.assertEqual(self.client.put(url, {"room_ids": "x"}, format="json").status_code, 400)
        self.score(self.team_b)
        self.as_user(self.staff)
        self.assertEqual(self.client.delete(url).status_code, 200)
        self.assertFalse(GenericHackathonJudge.objects.filter(active=True).exists())
        self.assertEqual(GenericHackathonScore.objects.count(), 1)  # past scores stay
        self.assertEqual(self.client.get(f"{BASE}/staff/judges/").data["judges"], [])
        self.as_user(self.judge_user)
        self.assertEqual(self.client.get(f"{BASE}/judge/").status_code, 403)
        self.assertFalse(self.client.get(f"{BASE}/me/").data["is_judge"])
        self.as_user(self.staff)
        row = next(t for t in self.client.get(f"{BASE}/staff/scores/").data["teams"] if t["id"] == self.team_b.id)
        self.assertFalse(row["scores"][0]["still_judge"])

    def test_organisers_edit_criteria(self):
        current = self.criteria()
        self.assertEqual(GenericHackathonJudgingCriterion.objects.count(), 6)
        self.criteria()  # no duplicate defaults
        self.assertEqual(GenericHackathonJudgingCriterion.objects.count(), 6)
        keep = current[0]
        rows = [
            {"id": keep["id"], "label": "Originality", "help": "New idea?", "points": 20},
            {"label": "Kindness", "help": "", "points": 30},
        ]
        self.as_user(self.staff)
        response = self.client.put(f"{BASE}/staff/judging/criteria/", {"criteria": rows}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual([c["label"] for c in response.data["criteria"]], ["Originality", "Kindness"])
        self.assertEqual(response.data["criteria"][0]["id"], keep["id"])
        self.assertEqual(response.data["max_total"], 50)
        for bad in (
            [],
            [{"label": "", "points": 5}],
            [{"label": "A", "points": 0}],
            [{"label": "A", "points": 5}, {"label": "a", "points": 5}],
        ):
            self.assertEqual(
                self.client.put(f"{BASE}/staff/judging/criteria/", {"criteria": bad}, format="json").status_code,
                400,
            )
        self.as_user(self.judge_user)
        self.assertEqual(self.client.put(f"{BASE}/staff/judging/criteria/", {"criteria": rows}, format="json").status_code, 403)

    def test_new_criterion_marks_old_cards_incomplete(self):
        self.make_judge(room_ids=[self.room_a.id])
        self.score(self.team_a)
        rows = [{"id": c["id"], "label": c["label"], "help": c["help"], "points": c["points"]} for c in self.criteria()]
        rows.append({"label": "Kindness", "points": 10})
        self.as_user(self.staff)
        self.client.put(f"{BASE}/staff/judging/criteria/", {"criteria": rows}, format="json")
        self.as_user(self.judge_user)
        team = self.client.get(f"{BASE}/judge/").data["rooms"][0]["teams"][0]
        self.assertFalse(team["score"]["complete"])


class KindnessJudgeLinkTests(JudgingSetup):
    """Judges without a login score through a private link."""

    def add_link_judge(self, name="Elsa Tsia", rooms=None):
        self.as_user(self.staff)
        response = self.client.post(
            f"{BASE}/staff/judges/", {"name": name, "room_ids": rooms or [self.room_a.id]}, format="json",
        )
        self.assertEqual(response.status_code, 201)
        return response.data["judge"]

    def link_get(self, token):
        self.client.force_authenticate(None)
        return self.client.get(f"{BASE}/judge-link/", HTTP_X_JUDGE_LINK=token)

    def link_score(self, token, team, scores=None, **extra):
        scores = scores if scores is not None else self.full_scores()
        self.client.force_authenticate(None)
        return self.client.put(
            f"{BASE}/judge-link/scores/{team.id}/", {"scores": scores, **extra}, format="json", HTTP_X_JUDGE_LINK=token,
        )

    def test_name_only_judge_gets_a_link_once(self):
        judge = self.add_link_judge()
        token = judge["link_token"]
        self.assertGreaterEqual(len(token), 40)
        self.assertTrue(judge["has_link"])
        self.assertIsNone(judge["email"])
        stored = GenericHackathonJudge.objects.get(pk=judge["id"])
        self.assertNotEqual(stored.link_token_hash, token)
        self.assertNotIn(token, str(self.client.get(f"{BASE}/staff/judges/").data))

    def test_link_shows_only_that_judges_rooms_and_saves_scores(self):
        token = self.add_link_judge()["link_token"]
        sheet = self.link_get(token)
        self.assertEqual(sheet.status_code, 200)
        self.assertEqual(sheet["Cache-Control"], "private, no-store")
        self.assertEqual(sheet.data["judge"]["name"], "Elsa Tsia")
        self.assertEqual([r["name"] for r in sheet.data["rooms"]], ["Room A"])
        self.assertEqual(self.link_score(token, self.team_b).status_code, 404)
        self.assertEqual(self.link_score(token, self.team_a, comment="Lovely").status_code, 200)
        self.as_user(self.staff)
        row = next(t for t in self.client.get(f"{BASE}/staff/scores/").data["teams"] if t["id"] == self.team_a.id)
        self.assertEqual(row["scores"][0]["judge_name"], "Elsa Tsia")
        self.assertEqual(row["judge_count"], 1)

    def test_bad_missing_and_old_links_are_refused(self):
        judge = self.add_link_judge()
        for token in ("", "nope", "x" * 300):
            self.assertEqual(self.link_get(token).status_code, 403)
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(f"{BASE}/judge-link/").status_code, 403)
        self.as_user(self.staff)
        fresh = self.client.post(f"{BASE}/staff/judges/{judge['id']}/link/").data["judge"]["link_token"]
        self.assertEqual(self.link_get(judge["link_token"]).status_code, 403)
        self.assertEqual(self.link_get(fresh).status_code, 200)
        self.as_user(self.staff)
        self.assertEqual(self.client.delete(f"{BASE}/staff/judges/{judge['id']}/").status_code, 200)
        self.assertEqual(self.link_get(fresh).status_code, 403)
        self.assertEqual(self.link_score(fresh, self.team_a).status_code, 403)

    def test_link_for_another_event_does_not_work(self):
        token = self.add_link_judge()["link_token"]
        Hackathon.objects.create(name="Other", slug="other", description="", start_date="2026-12-04", end_date="2026-12-05")
        self.client.force_authenticate(None)
        self.assertEqual(
            self.client.get("/api/v1/hackathons/other/app/judge-link/", HTTP_X_JUDGE_LINK=token).status_code, 403,
        )

    def test_signed_in_judge_can_also_get_a_link_and_both_edit_one_card(self):
        response = self.make_judge(room_ids=[self.room_a.id])
        judge_id = response.data["judge"]["id"]
        self.as_user(self.staff)
        token = self.client.post(f"{BASE}/staff/judges/{judge_id}/link/").data["judge"]["link_token"]
        self.score(self.team_a, self.full_scores(2))
        self.link_score(token, self.team_a, self.full_scores(5))
        self.assertEqual(GenericHackathonScore.objects.count(), 1)
        self.assertEqual(set(GenericHackathonScore.objects.get().scores.values()), {5})
        self.as_user(self.staff)
        off = self.client.delete(f"{BASE}/staff/judges/{judge_id}/link/")
        self.assertFalse(off.data["judge"]["has_link"])
        self.assertEqual(self.link_get(token).status_code, 403)
        self.as_user(self.judge_user)
        self.assertEqual(self.client.get(f"{BASE}/judge/").status_code, 200)

    def test_link_only_judge_link_cannot_be_turned_off_without_removing(self):
        judge = self.add_link_judge()
        self.as_user(self.staff)
        self.assertEqual(self.client.delete(f"{BASE}/staff/judges/{judge['id']}/link/").status_code, 400)

    def test_adding_needs_an_email_or_a_name(self):
        self.as_user(self.staff)
        self.assertEqual(self.client.post(f"{BASE}/staff/judges/", {}, format="json").status_code, 400)
        self.assertEqual(self.client.post(f"{BASE}/staff/judges/", {"name": "x" * 121}, format="json").status_code, 400)

    def test_staff_link_endpoints_are_staff_only(self):
        judge = self.add_link_judge()
        self.as_user(self.judge_user)
        self.assertEqual(self.client.post(f"{BASE}/staff/judges/{judge['id']}/link/").status_code, 403)

    def test_a_session_cookie_is_ignored_on_the_link_endpoint(self):
        token = self.add_link_judge()["link_token"]
        self.client.force_authenticate(None)
        self.client.cookies["access_token"] = "garbage"
        self.assertEqual(self.client.get(f"{BASE}/judge-link/", HTTP_X_JUDGE_LINK=token).status_code, 200)
