"""One article with a part of every kind, for the tests."""
from founder_articles.document import FORMAT, checked

STORE = "https://pictures.example/"
MISSING = {"url": "", "asked": "A young gum tree beside a road", "caption": "Noon"}


def article(**changes):
    return checked({
        "format": FORMAT, "title": "How to pick a street tree", "description": "Choosing a tree that lasts.",
        "slug": "Pick a Street Tree!", "topics": ["Trees", "Trees", "Councils"],
        "author": {"name": "Ada Lovelace", "role": "Founder", "link": "https://example.com/ada", "picture": "face"},
        "main_picture": "hero",
        "pictures": {
            "hero": {"url": STORE + "hero.webp", "name": "A young gum.webp", "type": "image/webp", "width": 1600, "height": 900,
                     "alt": "A young gum on a footpath", "asked": "A young gum tree beside a road"},
            "shade": {"url": STORE + "shade.webp", "alt": "Shade [map]", "caption": "Shade * at noon"},
            "face": {"url": STORE + "ada.webp", "alt": "Ada"}},
        "files": {"list": {"url": STORE + "checklist.pdf", "type": "application/pdf", "title": "Planting checklist"}},
        "parts": [
            {"id": "intro", "kind": "text", "text": "Councils plant **thousands** of trees. See [our guide](/guides/trees)."},
            {"id": "why", "kind": "heading", "level": 2, "text": "Why C# #"},
            {"id": "points", "kind": "list", "ordered": False, "items": ["One", "Two  \nlines", "- dash", "2026. year"]},
            {"id": "steps", "kind": "list", "ordered": True, "items": ["First", "Second"]},
            {"id": "tip", "kind": "quote", "items": ["**Tip**", "Water it."]},
            {"id": "sizes", "kind": "table", "head": ["Tree", "Height | m"], "rows": [["Gum", "`a|b`"], ["Wattle"]]},
            {"id": "map", "kind": "picture", "picture": "shade"},
            {"id": "code", "kind": "code", "language": "js", "text": "let a = `x`;\n```\n"},
            {"id": "asked", "kind": "heading", "level": 2, "text": "Questions"},
            {"id": "often", "kind": "question", "question": "How often?", "items": ["Twice a week.", "More in *summer*."]},
            {"id": "book", "kind": "button", "text": "Book a visit", "link": "https://example.com/book"},
            {"id": "sheet", "kind": "file", "file": "list"},
            {"id": "sources", "kind": "heading", "level": 2, "text": "Sources"},
            {"id": "bureau", "kind": "source", "text": "Bureau", "link": "https://bom.example/a_b"},
            {"id": "council", "kind": "source", "text": "Council", "link": "https://council.example"},
        ],
        "notes": [{"part": "intro", "text": "This needs a source.", "words": "Councils plant thousands of trees."}],
        **changes})


def without_pictures(**changes):
    """The same article from a day on which neither of its two pictures could be made."""
    return article(pictures={**article()["pictures"], "hero": MISSING, "shade": MISSING}, **changes)


def part(document, part_id):
    return next((item for item in document["parts"] if item["id"] == part_id), None)
