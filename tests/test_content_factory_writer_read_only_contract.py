"""Execute actual writer entry bodies up to refusal, without importing Django or using a database."""
import ast
import builtins
from copy import deepcopy
import inspect
from pathlib import Path
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
WRITERS = (
    ("first_article_commands", "claim"),
    ("content_first_article", "start_first_article"),
    ("vibe_marketing_views", "_charge_roo_points_for_article"),
    ("vibe_marketing_views", "_queue_content_factory_run_authorized"),
    ("paid_article_commands", "execute"),
    ("dispatch_outbox", "reserve_dispatch"),
    ("vibe_marketing_views", "_call_content_factory_run_action"),
    ("article_review_views", "remote_review"),
    ("article_review_billing", "reserve_image_charge"),
)


class RefusedBeforeEffects(Exception):
    pass


class SavedReadReached(Exception):
    pass


def entry(module, name, imports):
    """Compile the real function only; unexpected imports/effects are test failures."""
    tree = ast.parse((ROOT / "content_factory" / (module + ".py")).read_text())
    function = deepcopy(next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name))
    function.decorator_list = []
    function.returns = None
    for arg in (*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs):
        arg.annotation = None

    def require_writable():
        raise RefusedBeforeEffects()

    def guarded_import(name, *args, **kwargs):
        imports.append(name)
        if name in {"service_capabilities", "content_factory.service_capabilities"}:
            return SimpleNamespace(require_writable=require_writable)
        raise AssertionError("Writer reached another dependency before capability refusal: " + name)

    def read_boundary():
        raise SavedReadReached()

    namespace = {"__builtins__": {**vars(builtins), "__import__": guarded_import},
                 "views": SimpleNamespace(require_unlocked_remote_call=read_boundary)}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[function], type_ignores=[])), str(ROOT / module), "exec"), namespace)
    return namespace[name]


class ContentFactoryWriterReadOnlyContractTests(unittest.TestCase):
    def test_mutation_entries_refuse_before_claim_debit_writer_or_provider_dependencies(self):
        for module, name in WRITERS:
            with self.subTest(module=module, function=name):
                imports = []
                function = entry(module, name, imports)
                args = {key: {} if key == "payload" else object()
                        for key, parameter in inspect.signature(function).parameters.items()
                        if parameter.default is inspect.Parameter.empty}
                if name == "remote_review":
                    args["payload"] = {}
                with self.assertRaises(RefusedBeforeEffects):
                    function(**args)
                self.assertEqual(len(imports), 1)

    def test_remote_review_saved_get_keeps_its_existing_unlocked_read_boundary(self):
        imports = []
        function = entry("article_review_views", "remote_review", imports)
        with self.assertRaises(SavedReadReached):
            function(object(), payload=None)
        self.assertEqual(imports, [])
