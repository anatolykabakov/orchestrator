"""Confluence и флеймграфы для модели (02.12 ADAS-55753): ссылки на страницы, текст страницы, разбор SVG."""

import os
import tempfile
import unittest

from orchestrator.services import flamegraph
from orchestrator.services.integrations.confluence import parse_ref, storage_to_text


def _svg(frames):
    body = "".join(f"<g><title>{n} ({s:,} samples, {p}%)</title><rect/></g>" for n, s, p in frames)
    path = os.path.join(tempfile.mkdtemp(), "fg.svg")
    with open(path, "w", encoding="utf-8") as f:
        f.write(f"<svg>{body}</svg>")
    return path


class ConfluenceTest(unittest.TestCase):
    def test_parse_ref_forms(self):
        self.assertEqual(
            parse_ref("https://confluence.e-kama.com/display/ADAS/1+Profiling+results%3A+eng+build"),
            {"space": "ADAS", "title": "1 Profiling results: eng build"},
        )
        self.assertEqual(parse_ref("https://c/pages/viewpage.action?pageId=217392105"), {"id": "217392105"})
        self.assertEqual(parse_ref("https://c/spaces/ADAS/pages/241801388/x"), {"id": "241801388"})
        self.assertEqual(parse_ref("217392105"), {"id": "217392105"})
        with self.assertRaises(ValueError):
            parse_ref("https://c/wiki/whatever")

    def test_storage_to_text_tables_and_attachments(self):
        storage = (
            "<h2>Замер</h2><p>eng &amp; prod</p><table><tr><th>node</th><th>%</th></tr>"
            "<tr><td>dof</td><td>22</td></tr></table>"
            '<p><ac:link><ri:attachment ri:filename="fg_24_11_2026.svg"/></ac:link></p>'
        )
        text = storage_to_text(storage)
        self.assertIn("## Замер", text)
        self.assertIn("eng & prod", text)
        self.assertIn("| node | % |", text)
        self.assertIn("| dof | 22 |", text)
        self.assertIn("[вложение: fg_24_11_2026.svg]", text)


class FlamegraphTest(unittest.TestCase):
    def test_top_by_name_with_grep(self):
        path = _svg([("all", 1000, 100), ("aw_pool_&lt;0&gt;", 300, 30), ("pthread_cond_wait", 100, 10),
                     ("pthread_cond_wait", 50, 5), ("dof", 200, 20)])
        out = flamegraph.top(path, grep="aw_pool|pthread")
        self.assertIn("30.00%", out)
        self.assertIn("aw_pool_<0>", out)  # html-сущности раскрыты
        self.assertIn("15.00%", out)  # pthread_cond_wait — сумма двух кадров
        self.assertNotIn("dof", out.split("\n", 2)[-1])

    def test_compare_in_shares_of_root(self):
        a = _svg([("all", 1000, 100), ("pthread_cond_wait", 100, 10), ("ACCPlanner", 50, 5)])
        b = _svg([("all", 2000, 100), ("pthread_cond_wait", 400, 20), ("aw_da_<0>", 100, 5)])
        out = flamegraph.compare(a, b)
        self.assertIn("10.00% →   20.00%  (+10.00 п.п.)  pthread_cond_wait", out)  # длины разные — в долях
        self.assertIn("(-5.00 п.п.)  ACCPlanner", out)
        self.assertIn("(+5.00 п.п.)  aw_da_<0>", out)

    def test_not_a_flamegraph(self):
        path = os.path.join(tempfile.mkdtemp(), "x.svg")
        with open(path, "w") as f:
            f.write("<svg/>")
        with self.assertRaises(ValueError):
            flamegraph.top(path)


if __name__ == "__main__":
    unittest.main()
