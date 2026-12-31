"""MLAI Wrapped from the member's tagged person (``wrapped_people``), with no database or network.

media-intel is a labelled stand-in answering its people, Wrapped and render tools; nothing here reaches it.
"""

from datetime import datetime, timedelta, timezone as tz
from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase

from community_chat import media_intel_shows as mi
from community_chat import wrapped_people as people
from community_chat.wrapped_models import MEDIA_INTEL, PEOPLE, WRAPPED_DELETE, WrappedRequest, show_withdrawal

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

    def test_a_cut_made_here_stays_known_as_made_here_after_the_request_is_opened_again(self):
        for label, lost in (("answer kept", False), ("answer lost", True)):
            with self.subTest(label):
                self.mi = FakeMediaIntel()
                mi.call.side_effect = self.mi
                people.forget_directory()
                row = started(NEW)
                show = dict(row.show)
                if lost:
                    self.mi.refuse["create_wrapped"] = mi.ShowError("unavailable", transient=True)
                    with self.assertRaises(mi.ShowError):
                        people._find_cut(row, show, NOW)
                    del self.mi.refuse["create_wrapped"]
                    self.mi("create_wrapped", {"person_id": NEW, "cut_name": "Kim Nguyen - MLAI Wrapped 2026"})
                else:
                    people._find_cut(row, show, NOW)
                row.show = show
                # A status read opens it again for the same person an hour later.
                later = NOW + timedelta(hours=1)
                people.opened(row, {"match": "matched", "person_id": NEW, "linked_by": "name"}, later)
                show = dict(row.show)
                people.forget_directory()
                self.mi.calls.clear()
                people._find_cut(row, show, later)
                self.assertEqual((show["wrapped_id"], show["made_here"]), (WRAPPED_NEW, True))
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


DESTINATION = "au-destination"
# When a record written at ``NOW`` says it was written: Unix seconds.
WRITTEN_AT = int(NOW.timestamp())


def shown(cut, wrapped_id, *, made_here, **show):
    """A people-route request showing ``cut``, as the worker leaves it once the cut is chosen."""
    return WrappedRequest(maker=PEOPLE, year=2026, state=State.READY, show_id=cut, display_name="Kim Nguyen",
                          show={"route": "people", "match": "matched", "person_id": TWIN, "linked_by": "name",
                                "destination": DESTINATION, "started_at": (NOW - timedelta(minutes=5)).isoformat(),
                                "cut_id": cut, "wrapped_id": wrapped_id, "made_here": made_here, **show})


WRITTEN = {"person_id": TWIN, "name": "Kim Nguyen"}


def record(what, name=None):
    """The deletion record written at ``NOW`` for ``what``, clearing ``name`` on ``TWIN`` when given."""
    return f"{WRAPPED_DELETE}{what}@{DESTINATION}~{WRITTEN_AT}" + (f"/{TWIN}/{name}" if name else "")


class WithdrawalTests(SimpleTestCase):
    """Deleting a member's Wrapped schedules ``delete_wrapped`` in media-intel, run once the caller commits."""

    def setUp(self):
        super().setUp()
        self.schedule = self.enterContext(patch("community_chat.wrapped._schedule"))
        self.event = self.enterContext(patch("community_chat.wrapped._event"))
        self.on_commit = self.enterContext(patch.object(people.transaction, "on_commit"))
        self.enterContext(patch.object(people.timezone, "now", return_value=NOW))

    def scheduled(self):
        return [call.args[0] for call in self.schedule.call_args_list]

    def test_a_people_request_never_withdraws_a_show(self):
        self.assertIsNone(show_withdrawal(shown(CUT_ALAN, WRAPPED_ALAN, made_here=False)))

    def test_withdrawal_deletes_the_wrapped_whichever_way_its_cut_was_made(self):
        cases = [
            # (what the request shows, how its cut was made, a name its photo match wrote, the record)
            ("advance cut", CUT_ALAN, WRAPPED_ALAN, False, None, record(WRAPPED_ALAN)),
            ("advance cut, name written", CUT_ALAN, WRAPPED_ALAN, False, WRITTEN, record(WRAPPED_ALAN, "Kim Nguyen")),
            ("selfie cut", CUT_NEW, WRAPPED_NEW, True, None, record(WRAPPED_NEW)),
            ("selfie cut, name written", CUT_NEW, WRAPPED_NEW, True, WRITTEN, record(WRAPPED_NEW, "Kim Nguyen")),
        ]
        for label, cut, wrapped_id, made_here, written, expected in cases:
            with self.subTest(label):
                self.schedule.reset_mock()
                self.event.reset_mock()
                self.on_commit.reset_mock()
                extra = {"linked_by": "photo", "tagged": dict(written)} if written else {}
                row = shown(cut, wrapped_id, made_here=made_here, **extra)
                self.assertEqual(people.forget(row, "withdrawn"), expected)
                self.assertEqual(self.scheduled(), [expected])
                self.event.assert_called_once_with(row, "wrapped_to_delete", wrapped_id=wrapped_id, cut_id=cut,
                                                   made_here=made_here, clears_name=bool(written),
                                                   reason="withdrawn")
                # The event never holds the name.
                self.assertNotIn("Kim Nguyen", repr(self.event.call_args))
                # media-intel is asked only once the withdrawal commits.
                self.on_commit.assert_called_once()
                with patch("community_chat.wrapped.purge") as purge:
                    self.on_commit.call_args.args[0]()
                purge.assert_called_once_with(expected)

    def test_a_name_written_before_any_cut_was_chosen_is_still_cleared(self):
        # The photo match named the person, then the cut wasn't chosen yet (a later turn, an error, a refusal).
        row = started(TWIN, linked_by="photo", tagged=dict(WRITTEN))
        expected = record("name", "Kim Nguyen")
        self.assertEqual(people.forget(row, "withdrawn"), expected)
        self.event.assert_called_once_with(row, "wrapped_to_delete", wrapped_id=None, cut_id=None, made_here=False,
                                           clears_name=True, reason="withdrawn")
        self.assertEqual(people.deletion(row, "account_deleted"), expected)

    def test_a_wrapped_whose_making_lost_its_answer_is_found_by_person_and_time(self):
        row = started(NEW, making=True)
        since = int((NOW - timedelta(minutes=1)).timestamp())
        self.assertEqual(people.forget(row, "withdrawn"),
                         f"{WRAPPED_DELETE}made.{NEW}.{since}@{DESTINATION}~{WRITTEN_AT}")
        row = started(TWIN, making=True, linked_by="photo", tagged=dict(WRITTEN))
        self.assertEqual(people.deletion(row, "account_deleted"),
                         f"{WRAPPED_DELETE}made.{TWIN}.{since}@{DESTINATION}~{WRITTEN_AT}/{TWIN}/Kim Nguyen")

    def test_a_name_an_operator_or_a_name_match_linked_is_never_cleared(self):
        for linked_by in ("operator", "name"):
            with self.subTest(linked_by):
                row = shown(CUT_ALAN, WRAPPED_ALAN, made_here=False, linked_by=linked_by)
                self.assertEqual(people.deletion(row, "withdrawn"), record(WRAPPED_ALAN))

    def test_account_deletion_records_the_same_deletion(self):
        row = shown(CUT_NEW, WRAPPED_NEW, made_here=True, linked_by="photo", tagged=dict(WRITTEN))
        self.assertEqual(people.deletion(row, "account_deleted"), record(WRAPPED_NEW, "Kim Nguyen"))

    def test_nothing_is_deleted_before_a_cut_or_a_name_or_for_another_maker(self):
        self.assertIsNone(people.forget(started(TWIN), "withdrawn"))
        self.assertIsNone(people.forget(WrappedRequest(maker=MEDIA_INTEL, show={"wrapped_id": WRAPPED_NEW}),
                                        "withdrawn"))
        self.schedule.assert_not_called()

    def test_relinking_deletes_only_a_cut_made_here_and_clears_a_name_written_either_way(self):
        found = shown(CUT_ALAN, WRAPPED_ALAN, made_here=False)
        self.assertIsNone(people.forget(found, "relinked"), "a cut found already made is that person's")
        named = shown(CUT_ALAN, WRAPPED_ALAN, made_here=False, linked_by="photo", tagged=dict(WRITTEN))
        self.assertEqual(people.forget(named, "relinked"), record("name", "Kim Nguyen"))
        made = shown(CUT_NEW, WRAPPED_NEW, made_here=True, linked_by="photo", tagged=dict(WRITTEN))
        self.assertEqual(people.forget(made, "relinked"), record(WRAPPED_NEW, "Kim Nguyen"))

    def test_opening_again_keeps_what_it_made_for_the_same_person_and_deletes_it_for_another(self):
        with patch.object(mi, "destination", return_value=DESTINATION):
            row = shown(CUT_NEW, WRAPPED_NEW, made_here=True, linked_by="photo", tagged=dict(WRITTEN))
            people.opened(row, {"match": "matched", "person_id": TWIN, "linked_by": "name"}, NOW)
            self.assertEqual((row.show["tagged"], row.show["made_here_wrapped_id"]), (WRITTEN, WRAPPED_NEW))
            self.schedule.assert_not_called()
            # Linked to someone else before its cut is chosen again: what it made, and the name, still go.
            people.opened(row, {"match": "matched", "person_id": SAM, "linked_by": "operator"}, NOW)
            self.assertNotIn("tagged", row.show)
            self.assertEqual(self.scheduled(), [record(WRAPPED_NEW, "Kim Nguyen")])

    def test_a_name_too_long_to_record_is_left_rather_than_guessed(self):
        row = shown(CUT_NEW, WRAPPED_NEW, made_here=True, linked_by="photo", tagged={"person_id": TWIN,
                                                                                    "name": "K" * 200})
        self.assertEqual(people.deletion(row, "withdrawn"), record(WRAPPED_NEW))
        row = started(TWIN, linked_by="photo", tagged={"person_id": TWIN, "name": "K" * 200})
        self.assertIsNone(people.deletion(row, "withdrawn"))

    def test_the_longest_name_written_fits_every_record(self):
        name = "K" * people.TAG_NAME_MAX
        # The workspace's destination is a 64-character hash; the record keeps its start.
        rows = [shown(CUT_NEW, WRAPPED_NEW, made_here=True, destination="d" * 64, linked_by="photo",
                      tagged={"person_id": TWIN, "name": name}),
                started(TWIN, making=True, destination="d" * 64, linked_by="photo",
                        tagged={"person_id": TWIN, "name": name})]
        for row in rows:
            prefix = people.deletion(row, "withdrawn")
            self.assertTrue(prefix.endswith(f"@{'d' * 16}~{WRITTEN_AT}/{TWIN}/{name}"), prefix)
            self.assertLessEqual(len(prefix), 255)

    def test_an_old_show_request_still_withdraws_its_show(self):
        row = WrappedRequest(maker=MEDIA_INTEL, show_id="8d2b1c3e-0000-4000-8000-000000000001", show={})
        self.assertTrue(show_withdrawal(row))


def receipt(arguments):
    """media-intel's ``delete_wrapped`` receipt, as the shared contract gives it."""
    wrapped_id = arguments.get("wrapped_id")
    return {"deleted": True, "wrapped_id": wrapped_id, "already_gone": wrapped_id is None,
            "cut_deleted": wrapped_id is not None, "renders_queued_for_removal": int(wrapped_id is not None),
            "assets_removed": 4 if wrapped_id else 0, "name_cleared": "clear_name" in arguments,
            "name_kept_reason": None}


class DeleteWrappedTests(SimpleTestCase):
    """The worker's call for a scheduled deletion (``wrapped.purge``), against the ``delete_wrapped`` contract."""

    def setUp(self):
        super().setUp()
        self.call = self.enterContext(patch.object(mi, "call"))
        self.enterContext(patch.object(mi, "destination", return_value=DESTINATION))
        self.shown = self.enterContext(patch.object(people, "_shown", return_value=False))
        self.linked = self.enterContext(patch.object(people, "_linked", return_value=False))
        self.made = []
        self.call.side_effect = lambda tool, arguments: (
            {"wrapped": self.made} if tool == "list_wrapped" else receipt(arguments))

    def tail(self, what, name=None):
        return record(what, name)[len(WRAPPED_DELETE):]

    def sent(self):
        return [call.args[1] for call in self.call.call_args_list if call.args[0] == "delete_wrapped"]

    def test_the_wrapped_and_the_exact_name_written_are_sent(self):
        people.delete_wrapped(self.tail(WRAPPED_NEW, "Kim / Nguyen @ MLAI ~ 2"))
        self.assertEqual(self.sent(), [{"wrapped_id": WRAPPED_NEW,
                                        "clear_name": {"person_id": TWIN, "name": "Kim / Nguyen @ MLAI ~ 2"}}])

    def test_without_a_written_name_no_name_is_cleared(self):
        people.delete_wrapped(self.tail(WRAPPED_ALAN))
        self.assertEqual(self.sent(), [{"wrapped_id": WRAPPED_ALAN}])

    def test_a_name_alone_is_cleared_with_nothing_deleted(self):
        people.delete_wrapped(self.tail("name", "Kim Nguyen"))
        self.assertEqual(self.sent(), [{"clear_name": WRITTEN}])
        # The receipt may leave ``wrapped_id`` out.
        self.call.side_effect = lambda tool, arguments: {"deleted": True, "already_gone": True, "cut_deleted": False,
                                                         "assets_removed": 0, "name_cleared": False,
                                                         "name_kept_reason": "renamed"}
        people.delete_wrapped(self.tail("name", "Kim Nguyen"))

    def test_a_name_alone_waits_while_a_live_request_is_linked_to_that_person(self):
        self.linked.return_value = True
        with self.assertRaises(people.StillInUse):
            people.delete_wrapped(self.tail("name", "Kim Nguyen"))
        self.linked.assert_called_once_with(TWIN)
        self.assertEqual(self.sent(), [])

    def test_already_gone_and_a_kept_name_count_as_done(self):
        self.call.side_effect = lambda tool, arguments: {
            "deleted": True, "wrapped_id": WRAPPED_NEW, "already_gone": True, "cut_deleted": False,
            "renders_queued_for_removal": 0, "assets_removed": 0, "name_cleared": False, "name_kept_reason": "renamed"}
        people.delete_wrapped(self.tail(WRAPPED_NEW, "Kim Nguyen"))

    def test_anything_short_of_a_receipt_is_retried(self):
        for answer in ({}, {"deleted": True}, {"deleted": True, "wrapped_id": WRAPPED_ALAN},
                       {"deleted": False, "wrapped_id": WRAPPED_NEW}):
            with self.subTest(answer=answer):
                self.call.side_effect = None
                self.call.return_value = answer
                with self.assertRaises(mi.ShowError) as raised:
                    people.delete_wrapped(self.tail(WRAPPED_NEW))
                self.assertTrue(raised.exception.transient)
        # A name alone is not confirmed by a receipt for some Wrapped.
        self.call.return_value = {"deleted": True, "wrapped_id": WRAPPED_NEW}
        with self.assertRaises(mi.ShowError):
            people.delete_wrapped(self.tail("name", "Kim Nguyen"))

    def made_for(self, person, *created):
        self.made[:] = [{"wrapped_id": f"01a2a000-0000-7000-8000-00000000f{index:03d}", "cut_id": CUT_NEW,
                         "person_id": person, "created_at": when.isoformat()} for index, when in enumerate(created)]
        return [entry["wrapped_id"] for entry in self.made]

    def test_a_wrapped_whose_making_lost_its_answer_is_deleted_when_it_is_the_only_one(self):
        since = int((NOW - timedelta(minutes=10)).timestamp())
        target = f"made.{TWIN}.{since}@{DESTINATION}~{WRITTEN_AT}/{TWIN}/Kim Nguyen"
        _, made = self.made_for(TWIN, NOW - timedelta(hours=1), NOW - timedelta(minutes=5))
        # The first was made before it started making, and Alan's is another person's: neither is it.
        self.made.append({"wrapped_id": WRAPPED_ALAN, "cut_id": CUT_ALAN, "person_id": ALAN,
                          "created_at": (NOW - timedelta(minutes=5)).isoformat()})
        people.delete_wrapped(target)
        self.assertEqual(self.sent(), [{"wrapped_id": made, "clear_name": WRITTEN}])

    def test_with_none_made_only_the_name_goes(self):
        since = int((NOW - timedelta(minutes=10)).timestamp())
        # Made after the record was written (beyond the clock margin): another request's.
        self.made_for(TWIN, NOW + timedelta(minutes=10))
        people.delete_wrapped(f"made.{TWIN}.{since}@{DESTINATION}~{WRITTEN_AT}/{TWIN}/Kim Nguyen")
        self.assertEqual(self.sent(), [{"clear_name": WRITTEN}])
        self.call.reset_mock()
        people.delete_wrapped(f"made.{TWIN}.{since}@{DESTINATION}~{WRITTEN_AT}")
        self.assertEqual(self.sent(), [])

    def test_with_more_than_one_made_an_operator_decides(self):
        since = int((NOW - timedelta(minutes=10)).timestamp())
        # Within the clock margin both could be it.
        self.made_for(TWIN, NOW - timedelta(minutes=5), NOW + timedelta(minutes=1))
        with self.assertRaises(people.Parked) as parked:
            people.delete_wrapped(f"made.{TWIN}.{since}@{DESTINATION}~{WRITTEN_AT}")
        self.assertEqual(parked.exception.until, people.PARKED)
        # A name it holds is looked at again when it may be kept no longer.
        with self.assertRaises(people.Parked) as parked:
            people.delete_wrapped(f"made.{TWIN}.{since}@{DESTINATION}~{WRITTEN_AT}/{TWIN}/Kim Nguyen")
        self.assertEqual(parked.exception.until, NOW + timedelta(days=30))
        self.assertEqual(self.sent(), [])

    def test_a_name_dropped_unconfirmed_leaves_nothing_to_send(self):
        with self.assertRaises(people.Parked):
            people.delete_wrapped(f"name@{DESTINATION}~{WRITTEN_AT}/{TWIN}")
        people.delete_wrapped(f"{WRAPPED_NEW}@{DESTINATION}~{WRITTEN_AT}/{TWIN}")
        self.assertEqual(self.sent(), [{"wrapped_id": WRAPPED_NEW}])

    def test_another_workspace_or_a_live_request_showing_it_waits(self):
        with self.assertRaises(mi.ShowError) as raised:
            people.delete_wrapped(f"{WRAPPED_NEW}@another-dest~{WRITTEN_AT}")
        self.assertEqual(raised.exception.code, "cleanup_destination_changed")
        self.shown.return_value = True
        with self.assertRaises(people.StillInUse):
            people.delete_wrapped(self.tail(WRAPPED_NEW))
        self.call.assert_not_called()

    def test_a_record_keeps_the_start_of_the_workspaces_destination(self):
        mi.destination.return_value = "d" * 64
        people.delete_wrapped(f"{WRAPPED_NEW}@{'d' * 16}~{WRITTEN_AT}")
        self.assertEqual(self.sent(), [{"wrapped_id": WRAPPED_NEW}])

    def test_an_unreadable_record_is_never_sent(self):
        for target in ("not-a-uuid", f"{WRAPPED_NEW}@{DESTINATION}", f"{WRAPPED_NEW}~{WRITTEN_AT}junk",
                       f"{WRAPPED_NEW}@{DESTINATION}~{WRITTEN_AT}/not-a-person/Kim", f"name@{DESTINATION}~{WRITTEN_AT}",
                       f"made.not-a-person.1@{DESTINATION}~{WRITTEN_AT}"):
            with self.subTest(target=target), self.assertRaises(ValueError):
                people.delete_wrapped(target)
        self.call.assert_not_called()


class CleanupCallTests(SimpleTestCase):
    def test_a_deletion_keeps_retrying_while_new_requests_are_refused(self):
        with patch.object(mi, "_config", return_value=("https://mi.example.test", "workspace", "token")), \
                patch.object(mi, "approved_matcher", return_value=False), patch.object(mi.requests, "post") as post:
            with self.assertRaises(mi.ShowError) as raised:
                mi.call("delete_wrapped", {"wrapped_id": WRAPPED_NEW})
        self.assertEqual((raised.exception.code, raised.exception.transient), ("cleanup_destination_changed", True))
        post.assert_not_called()


class TagTests(FakeServiceMixin, SimpleTestCase):
    def test_an_unnamed_person_a_photo_matched_is_named_with_the_members_name(self):
        row = started(TWIN, linked_by="photo", tag_pending=True)
        show = dict(row.show)
        self.assertTrue(people._tag(row, show))
        self.assertEqual(dict(self.mi.calls)["name_person"], {"person_id": TWIN, "name": "Kim Nguyen"})
        self.assertNotIn("tag_pending", show)
        # Recorded exactly, so deleting the Wrapped clears this name and no other.
        self.assertEqual(show["tagged"], {"person_id": TWIN, "name": "Kim Nguyen"})

    def test_a_person_named_as_someone_else_meanwhile_is_never_renamed(self):
        row = started(SAM, linked_by="photo", tag_pending=True)
        self.assertFalse(people._tag(row, dict(row.show)))
        self.assertNotIn("name_person", self.mi.tools())

    def test_a_person_already_named_with_the_members_name_is_left_as_is(self):
        row = started(NEW, linked_by="photo", tag_pending=True)
        show = dict(row.show)
        self.assertTrue(people._tag(row, show))
        self.assertNotIn("name_person", self.mi.tools())
        # Someone else gave that name: deleting the Wrapped leaves it.
        self.assertNotIn("tagged", show)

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
