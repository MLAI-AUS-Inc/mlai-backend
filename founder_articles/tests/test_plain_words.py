"""A founder never reads our own words for things. MLAI Chat keeps a list of them (desktop/scripts/check-founder-copy.mjs),
and what is said here has to pass there too."""
import ast
import re
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
OURS = re.compile(r"\b(repositor(y|ies)|repos?|branch(es)?|pull requests?|PRs?|deploy\w*|production|merged?|commits?|CI|workflows?|adapters?|integrations?|"
                  r"verif\w+|operations?|receipts?|runs?|jobs?|workers?|backend|generator|Content Factory|Blocked|[a-z]+_[a-z_]+)\b")


class PlainWords(unittest.TestCase):
    def test_every_sentence_we_say(self):
        said = [(path.name, text) for path in HERE.glob("*.py") for text in sentences_in(path.read_text())]
        said += [("page.js", text) for text in re.findall(r'"([^"\n]*)"', (HERE / "page.js").read_text()) if " " in text]
        self.assertGreater(len(said), 150)
        for name, text in said:
            with self.subTest(module=name, text=text):
                self.assertIsNone(OURS.search(re.sub(r"\{\w+\}", "", text)))


def sentences_in(source):
    """The texts in a module, without the notes for ourselves and what goes into our log."""
    tree = ast.parse(source)
    notes = {id(node.body[0].value) for node in ast.walk(tree) if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef)) and ast.get_docstring(node)}
    texts = [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in notes]
    return [text for text in texts if " " in text and "%s" not in text]
