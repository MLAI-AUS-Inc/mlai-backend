"""Offline contract tests. No accounts, writes, external requests or migrations."""
import io
import itertools
import json
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

from django.http import Http404
from django.test import RequestFactory, SimpleTestCase, override_settings
from PIL import Image

from community_chat.volunteer import profile_milestones as milestones

from .policy import CATALOG, empty_outfit
from .portraits import ITEMS, PACK, _layers, portrait, portrait_url


@override_settings(SECRET_KEY="portrait-tests")
class PortraitTests(SimpleTestCase):
    def test_default_is_free_anonymous_and_has_still_alternative(self):
        url = portrait_url(empty_outfit())
        name = url.rsplit("/", 1)[-1]
        self.assertRegex(name, r"^00000-[a-f0-9]{24}\.webp$")
        for still in (False, True):
            path = name.replace(".webp", "-still.webp") if still else name
            response = portrait(RequestFactory().get("/"), path)
            self.assertIn("immutable", response["Cache-Control"])
            self.assertEqual(response["Content-Type"], "image/webp")
            with Image.open(io.BytesIO(response.content)) as frame:
                self.assertEqual(frame.size, (144, 144))
                self.assertEqual(frame.n_frames, 1 if still else 12)

    def test_current_catalogue_is_representable_in_the_immutable_pack(self):
        self.assertEqual(set(ITEMS), set(CATALOG))
        for slot, choices in CATALOG.items():
            self.assertTrue({item.id for item in choices}.issubset(ITEMS[slot]))

    def test_every_combination_has_artwork_and_masks(self):
        with zipfile.ZipFile(PACK) as archive:
            index = json.loads(archive.read("index.json"))
            files = set(archive.namelist())
        for key in itertools.product("012345", repeat=5):
            for position, layer in enumerate(_layers(index, key)):
                self.assertIn(layer["file"], files)
                if position:
                    self.assertIn(layer["mask"], files)

    def test_cannot_change_outfit_or_load_a_file(self):
        name = portrait_url(empty_outfit()).rsplit("/", 1)[-1]
        with patch("community_chat.roo_avatar.portraits.render") as renderer:
            for bad in ("../index.json", name.replace("00000-", "55555-"), name + "?url=other"):
                with self.assertRaises(Http404):
                    portrait(RequestFactory().get("/"), bad)
            renderer.assert_not_called()

    def test_badge_filter_retains_older_dates_and_excludes_other_sources(self):
        awards = [milestones._activity(f"badge:{n}", "badges", "Earned a badge",
                                      day=milestones.parse_date(f"2026-01-{n:02}")) for n in range(1, 14)]
        user = SimpleNamespace(pk=10)
        with patch.object(milestones, "_badge_awards", return_value=awards) as grants:
            result = milestones.profile_milestones(user, "badges")
        self.assertTrue(grants.call_args.kwargs["complete"])
        self.assertEqual(len(result["items"]), 13)
        self.assertEqual(result["items"][-1]["occurred_on"], "2026-01-01")
        self.assertIsNone(result["items"][-1]["occurred_at"])
