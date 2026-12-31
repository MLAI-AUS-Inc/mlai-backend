"""MLAI Wrapped from the member's tagged person (``wrapped_people``), with no database or network.

media-intel is a labelled stand-in answering its people, Wrapped and render tools; nothing here reaches it.
"""

from datetime import datetime, timedelta, timezone as tz
from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase

from community_chat import media_intel_shows as mi
from community_chat import wrapped_people as people
from community_chat.wrapped_models import MEDIA_INTEL, PEOPLE, WrappedRequest, show_withdrawal

State = WrappedRequest.State
NOW = datetime(2026, 12, 31, 2, tzinfo=tz.utc)
ALAN = "01a1be6a-5ef1-777e-ade0-9f2127506da1"
SAM = "01a1bf30-1acb-74d9-8181-1b01cd72f6c0"
SHAN = "01a297a2-a3cd-777d-a0cb-a91bb1c07557"
NEW = "01a2a000-0000-7000-8000-000000000001"
TWIN = "01a2a000-0000-7000-8000-000000000002"
CUT_ALAN = "01a29835-66da-778c-bd30-d7f9ef8caa10"
WRAPPED_ALAN = "01a29835-66d1-72ac-b071-50e297c5d5f2"
CUT_NEW = "01a2a000-0000-7000-8000-0000000000c1"
WRAPPED_NEW = "01a2a000-0000-7000-8000-0000000000a1"
RENDER = "01a2a000-0000-7000-8000-0000000000e1"
SHEET = "01a29813-623c-76f2-aa3e-aa336f476de0"
PROJECT = "01a295f6-10b4-750a-8162-4f10d22d60ab"


class FakeMediaIntel:
    """A labelled stand-in for media-intel's tools: the people, the Wrapped cuts and one render."""

    def __init__(self):
        self.calls = []
        self.people = [
            {"person_id": ALAN, "name": "Alan Philip", "named": True},
            {"person_id": SAM, "name": "Sam Donegan", "named": True},
            {"person_id": SHAN, "name": "Shan", "named": True},
            {"person_id": NEW, "name": "Kim Nguyen", "named": True},
            {"person_id": TWIN, "name": "Unknown person 12", "named": False},
        ]
        self.wrapped = [
            {"wrapped_id": WRAPPED_ALAN, "cut_id": CUT_ALAN, "person_id": ALAN, "person_name": "Alan Philip",
             "cut_name": "Alan Philip - MLAI Wrapped 2026", "created_at": "2026-12-21T10:46:06Z"},
            {"wrapped_id": "01a29c72-954a-71cc-b489-7c3156112bc0", "cut_id": "01a29c72-9553-738c-b337-32dd48bb30a5",
             "person_id": SHAN, "person_name": "Shan", "cut_name": "Shan Yang - MLAI Wrapped 2026",
             "created_at": "2026-12-22T06:31:24Z"},
        ]
        self.render = {"id": RENDER, "cut_id": None, "preset": "full", "state": "queued", "progress_pct": 0,
                       "is_current": True}
        self.view = {"cards_ready": 0, "cards_rendering": 0, "music": {"state": "placed"},
                     "options": {"sheet_id": SHEET, "project_id": PROJECT}}
        self.refuse = {}

    def __call__(self, tool, arguments):
        self.calls.append((tool, dict(arguments)))
        if tool in self.refuse:
            raise self.refuse[tool]
        if tool == "list_people":
            return {"people": self.people}
        if tool == "list_wrapped":
            return {"wrapped": self.wrapped}
        if tool == "get_wrapped":
            return {"wrapped_id": arguments["wrapped_id"], **self.view}
        if tool == "create_wrapped":
            self.wrapped.insert(0, {"wrapped_id": WRAPPED_NEW, "cut_id": CUT_NEW, "person_id": arguments["person_id"],
                                    "person_name": "Kim Nguyen", "cut_name": arguments["cut_name"],
                                    "created_at": NOW.isoformat()})
            return {"wrapped_id": WRAPPED_NEW, "cut_id": CUT_NEW}
        if tool == "place_wrapped_cards":
            return {"placed": 1}
        if tool == "name_person":
            for person in self.people:
                if person["person_id"] == arguments["person_id"]:
                    person.update(name=arguments["name"], named=True)
            return {"person_id": arguments["person_id"], "name": arguments["name"], "previous": None}
        if tool in ("start_render", "get_render"):
            return {**self.render, "cut_id": arguments["cut_id"]}
        raise AssertionError(f"unexpected tool {tool}")

    def tools(self):
        return [tool for tool, _ in self.calls]


class FakeServiceMixin:
    def setUp(self):
        super().setUp()
        self.mi = FakeMediaIntel()
        self.enterContext(patch.object(mi, "call", side_effect=self.mi))
        self.enterContext(patch.object(mi, "destination", return_value="au-destination"))
        self.events = self.enterContext(patch("community_chat.wrapped._event"))
        self.turn = self.enterContext(patch.object(people, "_heavy_turn", return_value=True))
        # Each test reads its own People: nothing kept by another test.
        for key in (people.DIRECTORY_KEY, people.DIRECTORY_READ_KEY):
            cache.delete(key)
            self.addCleanup(cache.delete, key)


class NameTests(SimpleTestCase):
    def test_case_spacing_punctuation_accents_and_honorifics_are_folded(self):
        self.assertEqual(people.normalise("  Dr. Sam   DONEGAN "), "sam donegan")
        self.assertEqual(people.normalise("Kaey-Lib Tan"), "kaey lib tan")
        self.assertEqual(people.normalise("Zoë O'Brien"), "zoe o brien")
        self.assertEqual(people.normalise("Prof Dr Anu Ganugapati"), "anu ganugapati")
        self.assertEqual(people.normalise(""), "")

    def test_only_a_unique_person_is_a_match(self):
        directory = {"names": {"alan philip": [ALAN], "sam donegan": [SAM], "jo lee": [NEW, TWIN]}}
        self.assertEqual(people.match(["Alan Philip"], directory), ("matched", ALAN))
        self.assertEqual(people.match(["Dr Sam Donegan", "Sam Donegan"], directory), ("matched", SAM))
        self.assertEqual(people.match(["Nobody Here"], directory), ("none", []))
        self.assertEqual(people.match(["Jo Lee"], directory), ("ambiguous", sorted([NEW, TWIN])))
        # A profile name and an account name pointing at two people is never guessed between.
        self.assertEqual(people.match(["Alan Philip", "Sam Donegan"], directory)[0], "ambiguous")


class DirectoryTests(FakeServiceMixin, SimpleTestCase):
    def test_named_people_and_their_cut_names_are_known_unknowns_are_not(self):
        directory = people.directory()
        self.assertEqual(directory["names"]["alan philip"], [ALAN])
        # "Shan" in People, "Shan Yang - MLAI Wrapped 2026" as a cut: both names are hers.
        self.assertEqual(directory["names"]["shan"], [SHAN])
        self.assertEqual(directory["names"]["shan yang"], [SHAN])
        self.assertNotIn(TWIN, directory["labels"])
        self.assertNotIn("unknown person 12", directory["names"])
        self.assertEqual(directory["labels"][NEW], "Kim Nguyen")
        self.assertEqual(directory["cuts"][ALAN][0]["cut_id"], CUT_ALAN)
        self.assertNotIn(NEW, directory["cuts"])

    def test_an_unreadable_answer_is_not_taken(self):
        self.mi.people = None
        with self.assertRaises(mi.ShowError) as caught:
            people.directory()
        self.assertTrue(caught.exception.transient)


class DirectoryCacheTests(FakeServiceMixin, SimpleTestCase):
    def test_a_kept_copy_serves_reads_for_a_minute_and_a_fresh_read_replaces_it(self):
        people.directory()
        self.assertEqual(self.mi.tools(), ["list_people", "list_wrapped"])
        self.mi.people, self.mi.wrapped = [], []
        self.assertIn(ALAN, people.directory(cached=True)["labels"])
        self.assertIsNotNone(people.directory_for_a_read())
        self.assertEqual(len(self.mi.calls), 2)
        # The worker and operators always read People, and keep what they read.
        self.assertNotIn(ALAN, people.directory()["labels"])
        self.assertNotIn(ALAN, people.directory(cached=True)["labels"])
        self.assertEqual(len(self.mi.calls), 4)

    def test_one_status_read_at_a_time_reads_people_while_nothing_is_kept(self):
        with patch.object(people, "_read_directory", side_effect=mi.ShowError("unavailable", transient=True)):
            with self.assertRaises(mi.ShowError):
                people.directory_for_a_read()
            # The read failed: the others wait out the gap instead of all asking media-intel again.
            self.assertIsNone(people.directory_for_a_read())
        cache.delete(people.DIRECTORY_READ_KEY)
        self.assertIn(ALAN, people.directory_for_a_read()["labels"])
        self.assertIn(ALAN, people.directory_for_a_read()["labels"])
        self.assertEqual(self.mi.tools(), ["list_people", "list_wrapped"])

    def test_an_unreachable_cache_reads_people_every_time(self):
        broken = patch.object(people.cache, "get", side_effect=OSError("down"))
        with broken, patch.object(people.cache, "set", side_effect=OSError("down")), \
                patch.object(people.cache, "add", side_effect=OSError("down")):
            people.directory_for_a_read()
            people.directory(cached=True)
        self.assertEqual(len(self.mi.calls), 4)

    def test_a_cut_is_found_in_the_kept_copy_but_never_made_from_it(self):
        people.directory()
        row = WrappedRequest(maker=PEOPLE, year=2026, display_name="Kim Nguyen")
        show = {"route": "people", "person_id": ALAN, "started_at": NOW.isoformat()}
        people._find_cut(row, show, NOW)
        self.assertEqual((show["cut_id"], len(self.mi.calls)), (CUT_ALAN, 2))
        # Kim has no cut in the kept copy: People is read again first, and a cut made here drops the copy.
        show = {"route": "people", "person_id": NEW, "started_at": NOW.isoformat()}
        people._find_cut(row, show, NOW)
        self.assertEqual(self.mi.tools()[2:], ["list_people", "list_wrapped", "get_wrapped", "create_wrapped"])
        self.assertIsNone(cache.get(people.DIRECTORY_KEY))


class LinkTests(FakeServiceMixin, SimpleTestCase):
    def link(self, names, previous=None):
        with patch.object(people, "member_names", return_value=names):
            return people.link_for(object(), previous)

    def test_a_unique_name_links_the_member_to_their_person(self):
        self.assertEqual(self.link(["Shan Yang"]), {"match": "matched", "person_id": SHAN, "linked_by": "name"})
        self.assertEqual(self.link(["Dr Sam Donegan"])["person_id"], SAM)

    def test_no_or_several_people_are_not_linked(self):
        self.assertEqual(self.link(["Grace Hopper"]), {"match": "none", "candidates": []})
        self.mi.people.append({"person_id": TWIN, "name": "Kim  Nguyen", "named": True})
        self.assertEqual(self.link(["Kim Nguyen"])["match"], "ambiguous")

    def test_an_operators_link_wins_over_the_name(self):
        previous = WrappedRequest(maker=PEOPLE, state=State.FAILED,
                                  show={"route": "people", "person_id": SAM, "linked_by": "operator"})
        self.assertEqual(self.link(["Alan Philip"], previous)["person_id"], SAM)

    def test_opening_queues_a_match_and_holds_the_rest_for_an_admin(self):
        row = WrappedRequest(maker=PEOPLE, year=2026)
        people.opened(row, {"match": "matched", "person_id": ALAN, "linked_by": "name"}, NOW)
        self.assertEqual((row.state, row.sync_after, row.show_id, row.failure_code), (State.QUEUED, NOW, None, ""))
        self.assertEqual(row.show["destination"], "au-destination")
        people.opened(row, {"match": "ambiguous", "candidates": [NEW, TWIN]}, NOW)
        self.assertEqual((row.state, row.failure_code, row.sync_after), (State.NEEDS_ATTENTION, "name_ambiguous", None))


def started(person=ALAN, **show):
    return WrappedRequest(maker=PEOPLE, year=2026, state=State.QUEUED, display_name="Kim Nguyen",
                          show={"route": "people", "match": "matched", "person_id": person, "linked_by": "name",
                                "destination": "au-destination", "started_at": (NOW - timedelta(minutes=1)).isoformat(),
                                **show})


class CutTests(FakeServiceMixin, SimpleTestCase):
    def test_the_persons_existing_cut_is_reused_never_remade(self):
        row = started(ALAN)
        show = dict(row.show)
        people._find_cut(row, show, NOW)
        self.assertEqual((show["cut_id"], show["wrapped_id"], show["made_here"]), (CUT_ALAN, WRAPPED_ALAN, False))
        self.assertEqual(str(row.show_id), CUT_ALAN)
        self.assertNotIn("create_wrapped", self.mi.tools())

    def test_a_person_with_no_cut_gets_one_like_the_existing_ones(self):
        row = started(NEW)
        show = dict(row.show)
        people._find_cut(row, show, NOW)
        self.assertEqual((show["cut_id"], show["made_here"]), (CUT_NEW, True))
        arguments = dict(self.mi.calls)["create_wrapped"]
        self.assertEqual(arguments, {
            "person_id": NEW, "sequence": "story", "animated": True, "music": "made",
            "intro_line": "MLAI Wrapped 2026", "cut_name": "Kim Nguyen - MLAI Wrapped 2026", "intro_name": "Kim Nguyen",
            "sheet_id": SHEET, "project_id": PROJECT,
        })

    def test_a_stat_sheet_without_their_row_falls_back_to_footage_numbers(self):
        calls = []

        def refuse_sheet(tool, arguments):
            if tool == "create_wrapped" and "sheet_id" in arguments:
                calls.append(arguments)
                raise mi.ShowError("refused", "No row for them in the sheet.", transient=False)
            return self.mi(tool, arguments)

        mi.call.side_effect = refuse_sheet
        show = dict(started(NEW).show)
        people._find_cut(started(NEW), show, NOW)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("sheet_id", dict(self.mi.calls)["create_wrapped"])
        self.assertTrue(show["made_here"])

    def test_a_cut_whose_start_answer_was_lost_is_still_known_as_made_here(self):
        self.mi.refuse["create_wrapped"] = mi.ShowError("unavailable", transient=True)
        row = started(NEW)
        show = dict(row.show)
        with self.assertRaises(mi.ShowError):
            people._find_cut(row, show, NOW)
        self.assertTrue(show["making"])
        # media-intel made it after all; the next read finds it.
        del self.mi.refuse["create_wrapped"]
        self.mi("create_wrapped", {"person_id": NEW, "cut_name": "Kim Nguyen - MLAI Wrapped 2026"})
        self.mi.calls.clear()
        people._find_cut(row, show, NOW)
        self.assertEqual((show["cut_id"], show["made_here"]), (CUT_NEW, True))
        self.assertNotIn("create_wrapped", self.mi.tools())

    def test_a_new_cuts_cards_and_music_are_placed_before_it_renders(self):
        show = {"wrapped_id": WRAPPED_NEW, "cut_id": CUT_NEW}
        self.mi.view.update(cards_rendering=3, music={"state": "preparing"})
        self.assertFalse(people._cards_settled(show))
        self.assertIn("place_wrapped_cards", self.mi.tools())
        self.mi.view.update(cards_rendering=0, cards_ready=0, music={"state": "placed"})
        self.assertTrue(people._cards_settled(show))
        self.assertTrue(show["cards_placed"])

    def test_cards_that_never_finish_do_not_hold_the_video_forever(self):
        show = {"wrapped_id": WRAPPED_NEW, "cut_id": CUT_NEW, "card_waits": people.CARD_WAITS}
        self.mi.view.update(cards_rendering=1)
        self.assertTrue(people._cards_settled(show))


class RenderTests(FakeServiceMixin, SimpleTestCase):
    def test_the_full_render_is_started_once_and_followed(self):
        row = started(ALAN)
        show = {**row.show, "cut_id": CUT_ALAN}
        self.assertFalse(people._render(row, show, NOW))
        self.assertEqual(dict(self.mi.calls)["start_render"], {"cut_id": CUT_ALAN, "preset": "full"})
        self.assertEqual((show["render_id"], row.state), (RENDER, State.MAKING))
        self.mi.render.update(state="running", progress_pct=40)
        self.mi.calls.clear()
        self.assertFalse(people._render(row, show, NOW))
        self.assertNotIn("start_render", self.mi.tools())
        self.assertEqual(people.member_view(row), None)
        row.show = show
        self.assertEqual(people.member_view(row), "Making your video… 40%")
        self.mi.render.update(state="done")
        self.assertTrue(people._render(row, show, NOW))

    def test_a_render_of_an_older_version_is_rendered_again_once(self):
        row = started(ALAN)
        show = {**row.show, "cut_id": CUT_ALAN, "render_id": RENDER}
        self.mi.render.update(state="done", is_current=False)
        self.assertFalse(people._render(row, show, NOW))
        self.assertNotIn("render_id", show)
        self.assertTrue(people._render(row, show, NOW))

    def test_a_failed_render_is_retried_once_then_fails_the_request(self):
        row = started(ALAN)
        show = {**row.show, "cut_id": CUT_ALAN, "render_id": RENDER}
        self.mi.render.update(state="failed")
        self.assertFalse(people._render(row, show, NOW))
        with self.assertRaises(mi.ShowError) as caught:
            people._render(row, show, NOW)
        self.assertFalse(caught.exception.transient)


class DeliveryTests(SimpleTestCase):
    def answer(self, **fields):
        return {"state": "done", "size_bytes": 1000, "width": 1920, "height": 1080,
                "download": {"url": "https://files.example.test/r.mp4"}, **fields}

    def test_the_video_head_and_size_are_checked_and_no_link_is_kept(self):
        with patch.object(mi, "checked_link", side_effect=lambda url: url), \
                patch.object(mi, "peek", return_value=(b"\0\0\0\x18ftyp", 1000)):
            video = people._checked_video(self.answer())
        self.assertEqual(video, {"source": MEDIA_INTEL, "content_type": "video/mp4", "size_bytes": 1000,
                                 "width": 1920, "height": 1080})

    def test_a_file_that_is_not_the_video_it_claims_is_refused(self):
        for head, served, fields in ((b"\0\0\0\x18moov", 1000, {}), (b"\0\0\0\x18ftyp", 999, {}),
                                     (b"\0\0\0\x18ftyp", 1000, {"size_bytes": None})):
            with self.subTest(head=head, served=served), \
                    patch.object(mi, "checked_link", side_effect=lambda url: url), \
                    patch.object(mi, "peek", return_value=(head, served)), self.assertRaises(mi.ShowError):
                people._checked_video(self.answer(**fields))

    def test_a_link_off_the_pinned_origins_is_refused(self):
        with patch.object(mi, "checked_link", side_effect=mi.ShowError("unapproved_destination", transient=False)), \
                self.assertRaises(mi.ShowError):
            people._download(self.answer())
        with self.assertRaises(mi.ShowError):
            people._download({"download": None})


class MediaLinkTests(FakeServiceMixin, SimpleTestCase):
    def ready(self):
        return WrappedRequest(pk="11111111-1111-4111-8111-111111111111", maker=PEOPLE, state=State.READY,
                              show_id=CUT_ALAN, video={"source": MEDIA_INTEL}, poster={"source": MEDIA_INTEL},
                              show={"route": "people", "cut_id": CUT_ALAN, "render_id": RENDER,
                                    "destination": "au-destination"})

    def test_a_fresh_checked_link_is_given_for_the_video(self):
        self.mi.render.update(state="done", download={"url": "https://files.example.test/r.mp4"})
        with patch.object(mi, "checked_link", side_effect=lambda url: url), \
                patch.object(people.cache, "get", return_value=None), patch.object(people.cache, "set"):
            self.assertEqual(people.media_link(self.ready(), "video"), "https://files.example.test/r.mp4")
        self.assertEqual(self.mi.calls[-1], ("get_render", {"cut_id": CUT_ALAN, "render_id": RENDER}))

    def test_no_media_intel_link_for_the_poster_or_a_request_not_ready(self):
        with self.assertRaises(mi.ShowError):
            people.media_link(self.ready(), "poster")
        row = self.ready()
        row.state = State.MAKING
        with self.assertRaises(mi.ShowError):
            people.media_link(row, "video")
        self.assertEqual(self.mi.calls, [])

    def test_the_old_makers_links_hand_people_requests_over(self):
        from community_chat import wrapped_media_intel as maker

        with patch.object(people, "media_link", return_value="link") as link:
            self.assertEqual(maker.media_link(self.ready(), "video"), "link")
        link.assert_called_once()


class WithdrawalTests(SimpleTestCase):
    def test_a_people_request_never_withdraws_a_show_or_touches_the_captains_cut(self):
        row = WrappedRequest(maker=PEOPLE, show_id=CUT_ALAN,
                             show={"route": "people", "cut_id": CUT_ALAN, "made_here": False,
                                   "destination": "au-destination"})
        self.assertIsNone(show_withdrawal(row))
        with patch("community_chat.wrapped._event") as event:
            people.forget(row, "withdrawn")
        event.assert_not_called()

    def test_a_cut_made_here_is_listed_for_deletion(self):
        row = WrappedRequest(maker=PEOPLE, show_id=CUT_NEW,
                             show={"route": "people", "cut_id": CUT_NEW, "wrapped_id": WRAPPED_NEW, "made_here": True})
        with patch("community_chat.wrapped._event") as event:
            people.forget(row, "withdrawn")
        event.assert_called_once_with(row, "cut_to_delete", cut_id=CUT_NEW, wrapped_id=WRAPPED_NEW,
                                      reason="withdrawn")

    def test_an_old_show_request_still_withdraws_its_show(self):
        row = WrappedRequest(maker=MEDIA_INTEL, show_id="8d2b1c3e-0000-4000-8000-000000000001", show={})
        self.assertTrue(show_withdrawal(row))


class TagTests(FakeServiceMixin, SimpleTestCase):
    def test_an_unnamed_person_a_photo_matched_is_named_with_the_members_name(self):
        row = started(TWIN, linked_by="photo", tag_pending=True)
        show = dict(row.show)
        self.assertTrue(people._tag(row, show))
        self.assertEqual(dict(self.mi.calls)["name_person"], {"person_id": TWIN, "name": "Kim Nguyen"})
        self.assertNotIn("tag_pending", show)

    def test_a_person_named_as_someone_else_meanwhile_is_never_renamed(self):
        row = started(SAM, linked_by="photo", tag_pending=True)
        self.assertFalse(people._tag(row, dict(row.show)))
        self.assertNotIn("name_person", self.mi.tools())

    def test_a_person_already_named_with_the_members_name_is_left_as_is(self):
        row = started(NEW, linked_by="photo", tag_pending=True)
        self.assertTrue(people._tag(row, dict(row.show)))
        self.assertNotIn("name_person", self.mi.tools())

    def test_a_member_without_a_real_name_never_names_anyone(self):
        row = started(TWIN, linked_by="photo", tag_pending=True)
        from community_chat.wrapped_stats import FALLBACK_NAME

        row.display_name = FALLBACK_NAME
        self.assertFalse(people._tag(row, dict(row.show)))
        self.assertNotIn("name_person", self.mi.tools())


class SpacingTests(FakeServiceMixin, SimpleTestCase):
    def test_create_and_render_wait_their_turn(self):
        self.turn.return_value = False
        with self.assertRaises(people._Later):
            people._find_cut(started(NEW), dict(started(NEW).show), NOW)
        row = started(ALAN)
        with self.assertRaises(people._Later):
            people._render(row, {**row.show, "cut_id": CUT_ALAN}, NOW)
        self.assertNotIn("create_wrapped", self.mi.tools())
        self.assertNotIn("start_render", self.mi.tools())
        # Following a render already started needs no turn.
        self.assertFalse(people._render(row, {**row.show, "cut_id": CUT_ALAN, "render_id": RENDER}, NOW))


class HeavyTurnTests(SimpleTestCase):
    def test_one_heavy_call_per_gap_across_workers(self):
        with patch.object(people.cache, "add", side_effect=[True, False]) as add:
            self.assertEqual((people._heavy_turn(), people._heavy_turn()), (True, False))
        add.assert_called_with(people.HEAVY_KEY, 1, people.HEAVY_GAP)
        with patch.object(people.cache, "add", side_effect=ConnectionError):
            self.assertTrue(people._heavy_turn())
