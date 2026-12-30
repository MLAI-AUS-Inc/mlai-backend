"""The saved article, what a founder can do to it, and what the website receives."""
import copy
import json
import random
import unittest

from founder_articles import edits, package
from founder_articles.document import FORMAT, NO_PICTURE, NotAnArticle, checked, current_notes, new_id, signed, words_in
from founder_articles.tests.sample import MISSING, STORE, article, part, without_pictures


def change(document, *commands, **more):
    return edits.changed(document, list(commands), **more).document


class DocumentTests(unittest.TestCase):
    def test_a_kept_article_is_the_same_when_it_is_read_again(self):
        document = article()
        self.assertEqual(checked(json.loads(json.dumps(document))), document)
        self.assertEqual((document["slug"], document["topics"]), ("pick-a-street-tree", ["Trees", "Councils"]))
        self.assertEqual(part(document, "sizes")["rows"], [["Gum", "`a|b`"], ["Wattle", ""]])

    def test_what_could_not_be_shown_is_refused(self):
        for changes in ({"title": "  "}, {"format": "other"}, {"parts": "x"}, {"parts": [{"id": "x1", "kind": "script"}]},
                        {"parts": [{"id": "../x", "kind": "text", "text": "a"}]}, {"parts": [{"id": "title", "kind": "text", "text": "a"}]},
                        {"parts": [{"id": "aa", "kind": "text", "text": "a"}, {"id": "aa", "kind": "text", "text": "b"}]},
                        {"parts": [{"id": "aa", "kind": "picture", "picture": "gone"}]}, {"main_picture": "gone"},
                        {"pictures": {"p1": {"url": "http://plain.example/a.png"}}}, {"pictures": {"p1": {"url": "javascript:1", "asked": "A tree"}}},
                        {"pictures": {"p1": {"url": ""}}}, {"pictures": {"p1": {"url": "", "asked": " "}}}, {"pictures": {"p1": {"asked": "A tree"}}}):
            with self.subTest(changes=changes), self.assertRaises(NotAnArticle):
                checked({"format": FORMAT, "title": "T", "parts": [], **changes})

    def test_a_note_is_shown_only_while_its_words_are_there(self):
        document = article()
        self.assertEqual(len(current_notes(document)), 1)
        edited = change(document, {"do": "words", "part": "intro", "at": "text", "html": "Councils plant many trees."})
        self.assertEqual(current_notes(edited), [])

    def test_cosmetic_changes_preserve_a_substantive_check(self):
        for text in ("Councils plant thousands of trees!", "Councils plant <i>thousands</i> of trees",
                     "COUNCILS plant thousands, of trees."):
            edited = change(article(), {"do": "words", "part": "intro", "at": "text", "html": text})
            self.assertEqual(current_notes(edited), article()["notes"])

    def test_a_picture_that_could_not_be_made_keeps_its_place_and_says_so(self):
        document = without_pictures(notes=[])
        self.assertEqual(checked(json.loads(json.dumps(document))), document)
        self.assertEqual(document["pictures"]["shade"]["asked"], MISSING["asked"])

        def said(document):
            self.assertLessEqual({note["text"] for note in current_notes(document)}, {NO_PICTURE})
            return [note["part"] for note in current_notes(document)]

        self.assertEqual(said(document), ["main-picture", "map"])
        # Saying that it is right doesn't settle it. It goes when the picture is there or the place is gone, and comes back with an undo.
        with self.assertRaises(edits.NoSuchPart):
            change(document, {"do": "settle", "part": "map", "words": ""})
        made = edits.changed(document, [{"do": "keep-picture", "id": "new", "picture": {"url": STORE + "new.webp"}},
                                        {"do": "show-picture", "part": "main-picture", "picture": "new"}], own=True)
        self.assertEqual(said(made.document), ["map"])
        left_out = edits.changed(made.document, [{"do": "remove", "part": "map"}])
        self.assertEqual(said(left_out.document), [])
        back = edits.put_back(left_out.document, left_out.change).document
        self.assertEqual((said(back), said(edits.put_back(back, made.change).document)), (["map"], ["main-picture", "map"]))

    def test_an_article_without_an_author_carries_the_startups_name_until_another_is_written(self):
        asks = {"part": "author", "text": "Choose whose name goes on it.", "words": ""}
        document = signed(article(author={}, notes=[asks]), "Banksia & Co")
        self.assertEqual((document["author"]["name"], current_notes(document)), ("Banksia & Co", [{**asks, "words": "Banksia & Co"}]))
        self.assertEqual(checked(document), document)
        for name in ("Amara Osei", ""):
            edited = change(document, {"do": "words", "part": "author", "at": "name", "html": name})
            self.assertEqual((edited["author"]["name"], current_notes(edited)), (name, []))
        chosen = article(notes=[asks])
        self.assertEqual((signed(chosen, "Banksia & Co"), current_notes(chosen)), (chosen, [asks]))


class ChangeTests(unittest.TestCase):
    def test_words_bold_and_links(self):
        document = change(article(), {"do": "words", "part": "intro", "at": "text", "html": 'New <b>words</b> <a href="/x">here</a>'},
                          {"do": "words", "part": "sizes", "at": "rows.1.1", "html": "3"}, {"do": "words", "part": "title", "html": "A <b>new</b> title"},
                          {"do": "words", "part": "often", "at": "question", "html": "When &amp; why?"},
                          {"do": "words", "part": "map", "at": "caption", "html": "Noon"}, {"do": "words", "part": "author", "at": "name", "html": "Grace"})
        self.assertEqual(part(document, "intro")["text"], "New **words** [here](/x)")
        self.assertEqual(part(document, "sizes")["rows"][1], ["Wattle", "3"])
        self.assertEqual((document["title"], part(document, "often")["question"]), ("A new title", "When & why?"))
        self.assertEqual((document["pictures"]["shade"]["caption"], document["author"]["name"]), ("Noon", "Grace"))

    def test_a_line_that_is_too_long_is_refused_and_never_cut(self):
        for name, at, longest in (("title", "text", 300), ("description", "text", 1_000), ("author", "name", 200), ("author", "bio", 2_000),
                                  ("often", "question", 1_000), ("book", "text", 1_000), ("bureau", "text", 1_000), ("map", "caption", 1_000)):
            with self.subTest(part=name, at=at):
                command = {"do": "words", "part": name, "at": at}
                self.assertIn("a" * longest, json.dumps(change(article(), {**command, "html": "a" * longest})))
                with self.assertRaisesRegex(NotAnArticle, f"up to {longest:,} characters"):
                    change(article(), {**command, "html": "a" * (longest + 1)})

    def test_a_part_can_become_another_kind_and_back(self):
        document = change(article(), {"do": "become", "part": "steps", "kind": "text"})
        names = [item["id"] for item in document["parts"]]
        index = names.index("steps")
        self.assertEqual([item["text"] for item in document["parts"][index:index + 2]], ["First", "Second"])
        document = change(document, {"do": "become", "part": "steps", "kind": "heading", "level": 3})
        self.assertEqual({**part(document, "steps")}, {"id": "steps", "kind": "heading", "level": 3, "text": "First"})
        document = change(document, {"do": "become", "part": "steps", "kind": "list", "ordered": True})
        self.assertEqual(part(document, "steps")["items"], ["First"])

    def test_all_commands_count_or_none(self):
        document = article()
        before = copy.deepcopy(document)
        with self.assertRaises(edits.NoSuchPart):
            change(document, {"do": "words", "part": "title", "html": "Changed"}, {"do": "remove", "part": "gone"})
        self.assertEqual(document, before)

    def test_the_page_cannot_do_what_only_the_server_may(self):
        with self.assertRaises(NotAnArticle):
            change(article(), {"do": "keep-picture", "id": "mine", "picture": {"url": "https://elsewhere.example/a.png"}})
        for command in ({"do": "set", "part": "map", "values": {"picture": "face"}}, {"do": "set", "part": "intro", "values": {"id": "x2"}},
                        {"do": "set", "part": "intro", "values": {"kind": "code"}}, {"do": "about", "values": {"pictures": {}}}, {"do": 1}, "x"):
            with self.subTest(command=command), self.assertRaises(NotAnArticle):
                change(article(), command)

    def test_two_people_meet_only_on_the_same_part(self):
        document = article()
        one = edits.changed(document, [{"do": "words", "part": "intro", "at": "text", "html": "One"}])
        two = edits.changed(document, [{"do": "words", "part": "why", "at": "text", "html": "Two"}, {"do": "move", "part": "tip", "after": ""}])
        self.assertFalse(one.touched & two.touched)
        self.assertTrue(one.touched & edits.changed(document, [{"do": "remove", "part": "intro"}]).touched)

    def test_every_change_can_be_taken_back_and_made_again(self):
        random_ = random.Random(5)

        def something(document):
            names, choice = [item["id"] for item in document["parts"]], random_.random()
            chosen = random_.choice(document["parts"])
            places = [at for at, _ in words_in(chosen)]
            if choice < .45 and places:
                return {"do": "words", "part": chosen["id"], "at": random_.choice(places), "html": random_.choice(["new <b>words</b>", "", "x<br>y"])}
            if choice < .6:
                return {"do": "add", "after": random_.choice(["", *names]), "part": {"id": new_id(), "kind": "text", "text": "added"}}
            if choice < .7:
                return {"do": "remove", "part": chosen["id"]}
            if choice < .9:
                return {"do": "move", "part": chosen["id"], "after": random_.choice(["", *names])}
            return {"do": "words", "part": "title", "html": f"Title {random_.randint(1, 99)}"}

        for _ in range(25):
            document, seen, rows = article(), [], []
            seen.append(document)

            def keep(result, **more):
                rows.insert(0, {"number": len(rows) + 1, "kind": "edit", **more, "change": result.change})
                return result.document

            for _ in range(15):
                result = edits.changed(document, [something(document)])
                if result.change:
                    document = keep(result)
                    self.assertEqual(checked(json.loads(json.dumps(document))), document)
                    seen.append(document)
            for expected in reversed(seen[:-1]):
                number = edits.next_to_undo(rows)
                document = keep(edits.put_back(document, next(row for row in rows if row["number"] == number)["change"]), kind="undo", takes_back=number)
                self.assertEqual(document, expected)
            self.assertIsNone(edits.next_to_undo(rows))
            for expected in seen[1:]:
                number = edits.next_to_redo(rows)
                document = keep(edits.put_back(document, next(row for row in rows if row["number"] == number)["change"]), kind="redo", takes_back=number)
                self.assertEqual(document, expected)
            self.assertIsNone(edits.next_to_redo(rows))


class PackageTests(unittest.TestCase):
    def test_the_whole_article_is_in_the_body(self):
        made = package.package(article(), article_id="a1")
        self.assertEqual(made["format"], "mlai-article-2")
        self.assertEqual(made["body_markdown"], (
            "Councils plant **thousands** of trees. See [our guide](/guides/trees).\n\n## Why C# \\#\n\n- One\n- Two  \n  lines\n- \\- dash\n- 2026\\. year\n\n"
            "1. First\n2. Second\n\n> **Tip**\n>\n> Water it.\n\n| Tree | Height &#124; m |\n| --- | --- |\n| Gum | `a\\|b` |\n| Wattle |  |\n\n"
            f"![Shade \\[map\\]]({STORE}shade.webp)\n\n*Shade \\* at noon*\n\n````js\nlet a = `x`;\n```\n````\n\n## Questions\n\n### How often?\n\nTwice a week.\n\n"
            f"More in *summer*.\n\n[Book a visit](https://example.com/book)\n\n[Planting checklist]({STORE}checklist.pdf)\n\n## Sources\n\n"
            "- [Bureau](https://bom.example/a_b)\n- [Council](https://council.example)\n"))
        self.assertIn('<img src="https://pictures.example/shade.webp" alt="Shade [map]" />', made["body_html"])
        self.assertIn("<th>Height | m</th>", made["body_html"])

    def test_fields_repeat_what_the_body_says_and_every_picture_is_listed(self):
        made = package.package(article(), article_id="a1")
        self.assertEqual(made["questions"], [{"question": "How often?", "answer": "Twice a week.\n\nMore in summer."}])
        self.assertEqual(made["button"], {"text": "Book a visit", "link": "https://example.com/book"})
        self.assertEqual([item["title"] for item in made["sources"]], ["Bureau", "Council"])
        self.assertEqual([item["url"] for item in made["pictures"]], [STORE + "hero.webp", STORE + "shade.webp", STORE + "ada.webp"])
        self.assertEqual((made["main_picture"], made["author"]["picture"]), (STORE + "hero.webp", STORE + "ada.webp"))
        self.assertEqual([item["name"] for item in made["files"]], ["list.pdf"])

    def test_the_place_of_a_missing_picture_is_not_handed_over(self):
        made, whole = (package.package(document, article_id="a1") for document in (without_pictures(), article()))
        self.assertEqual((made["main_picture"], [item["url"] for item in made["pictures"]]), ("", [STORE + "ada.webp"]))
        self.assertEqual(made["body_markdown"], whole["body_markdown"].replace(f"![Shade \\[map\\]]({STORE}shade.webp)\n\n*Shade \\* at noon*\n\n", ""))
        self.assertNotRegex(made["body_html"], "<img|Noon")

    def test_the_version_follows_the_content_and_returns_after_an_undo(self):
        document = article()
        first = package.version_of(document)
        result = edits.changed(document, [{"do": "words", "part": "intro", "at": "text", "html": "Other"}])
        self.assertNotEqual(package.version_of(result.document), first)
        self.assertEqual(package.version_of(edits.put_back(result.document, result.change).document), first)
        self.assertEqual(package.package(document, article_id="a1")["version"], first)


if __name__ == "__main__":
    unittest.main()
