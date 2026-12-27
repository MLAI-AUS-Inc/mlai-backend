"""A founder never reads our own words for things. The apps keep a list of them (desktop/scripts/check-founder-copy.mjs in
MLAI Chat), and what we send has to pass there too."""
import ast
import inspect
import re

from django.test import SimpleTestCase

from .. import by_yourself, connecting, leaving, older_screens, publishing, repositories, shown, shown_home, shown_website, state, tell, ways_out, words

OURS = re.compile(r"\b(repositor(y|ies)|repos?|branch(es)?|pull requests?|PRs?|deploy\w*|production|merged?|commits?|CI|workflows?|adapters?|integrations?|"
                  r"verif\w+|operations?|runs?|jobs?|workers?|backend|Needs you|Blocked|[a-z]+_[a-z_]+)\b")


class PlainWords(SimpleTestCase):
    def test_every_sentence_we_send(self):
        for module in (by_yourself, connecting, leaving, older_screens, publishing, repositories, shown, shown_home, shown_website, state, tell, ways_out, words):
            for text in sentences_in(module):
                with self.subTest(module=module.__name__, text=text):
                    self.assertIsNone(OURS.search(re.sub(r"\{\w+\}", "", text)))


def sentences_in(module):
    """The texts in a module, without the notes for ourselves and what goes into our log."""
    tree = ast.parse(inspect.getsource(module))
    notes = {id(node.body[0].value) for node in ast.walk(tree) if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef)) and ast.get_docstring(node)}
    texts = [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in notes]
    return [text for text in texts if " " in text and "=%s" not in text]
