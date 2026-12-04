"""Ни один модуль не определяет одно имя верхнего уровня дважды (def/class): второе молча перекрывает первое.

26.11: в replay/tool `_resolve` формул (ident, header) перекрыл `_resolve` пинов стенда (spec, store, bag) —
stand() с пином пакета падал TypeError, тесты не заметили."""

import ast
import glob
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestNoShadowedDefs(unittest.TestCase):
    def test_unique_top_level_defs(self):
        bad = []
        for top in ("agents", "services", "core", "runtime"):
            for f in glob.glob(os.path.join(ROOT, top, "**", "*.py"), recursive=True):
                tree = ast.parse(open(f, encoding="utf-8").read())
                seen = {}
                for node in tree.body:
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                        if node.name in seen:
                            bad.append(
                                f"{os.path.relpath(f, ROOT)}: {node.name} (стр. {seen[node.name]} и {node.lineno})"
                            )
                        seen[node.name] = node.lineno
        self.assertEqual(bad, [], "имя определено дважды — второе перекрывает первое")


if __name__ == "__main__":
    unittest.main()
