"""The level and badge gate catalogue; no database."""

import re
import unittest
from pathlib import Path

from community_chat.volunteer import gate_policy, ladder
from community_chat.volunteer.gate_policy import CATALOGUE, Gate, Requirement, validate
from community_chat.volunteer.profile_progression import badge_catalogue

VOLUNTEER = Path(gate_policy.__file__).resolve().parent


def gate(gate_id="test.gate", *options, kind="perk"):
    return Gate(gate_id, "Title", "Unlocks a thing.", options or (Requirement(min_level=3),), kind=kind)


class GateCatalogueTests(unittest.TestCase):
    def test_shipped_catalogue_is_valid_against_the_badge_catalogue(self):
        self.assertTrue(validate(CATALOGUE, set(badge_catalogue())))

    def test_ids_are_unique_and_index_matches(self):
        ids = [row.id for row in CATALOGUE]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(set(gate_policy.BY_ID), set(ids))

    def test_every_level_is_on_the_v6_ladder(self):
        for row in CATALOGUE:
            for option in row.options:
                if option.min_level is not None:
                    self.assertLessEqual(option.min_level, ladder.MAX_LEVEL)
                    self.assertGreaterEqual(option.min_level, 1)

    def test_every_row_ships_unlisted(self):
        self.assertEqual([row.id for row in CATALOGUE if row.listed], [])

    def test_promo_post_accepts_level_three_or_the_delivery_badge(self):
        promo = gate_policy.BY_ID["chat.promo_post"]
        self.assertEqual(
            promo.options,
            (Requirement(min_level=3), Requirement(badges=("hello.deliver",))),
        )
        self.assertEqual(gate_policy.BY_ID["committee.readiness"].kind, "readiness")

    def test_malformed_catalogues_are_refused(self):
        cases = {
            "duplicate": (gate("a"), gate("a")),
            "level zero": (gate("a", Requirement(min_level=0)),),
            "level 201": (gate("a", Requirement(min_level=201)),),
            "string level": (gate("a", Requirement(min_level="3")),),
            "empty option": (gate("a", Requirement()),),
            "unknown kind": (gate("a", kind="office"),),
            "no options": (Gate("a", "Title", "Unlocks.", ()),),
            "unknown badge": (gate("a", Requirement(badges=("not.a.badge",))),),
        }
        for name, catalogue in cases.items():
            with self.subTest(name), self.assertRaises(ValueError):
                validate(catalogue, set(badge_catalogue()))

    def test_unknown_badges_are_only_checked_when_a_catalogue_is_given(self):
        self.assertTrue(validate((gate("a", Requirement(badges=("future.badge",))),)))

    def test_gates_use_only_the_v6_ladder(self):
        banned = re.compile(r"\blevels\(|\bprogress\(|\bLEVELS\b|\bpolicy\.VERSION")
        for name in ("gates.py", "gate_policy.py"):
            source = (VOLUNTEER / name).read_text(encoding="utf-8")
            with self.subTest(name):
                self.assertIsNone(banned.search(source))
                self.assertNotRegex(source, r"from \.policy import (?!MICROROO, roo\n)")


if __name__ == "__main__":
    unittest.main()
