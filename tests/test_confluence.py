"""Confluence и флеймграфы для модели (02.12 ADAS-55753): ссылки на страницы, текст страницы, разбор SVG."""

import os
import tempfile
import unittest

from orchestrator.core.services import flamegraph
from orchestrator.core.services.integrations.confluence import parse_ref, storage_to_text


def _svg(frames, total=1000):
    """frames: (имя, уровень над корнем, x, сэмплы); ширина = сэмплы/total*1000 px, корень all — уровень 0."""
    rows = [("all", 0, 0.0, total)] + list(frames)
    body = "".join(
        f"<g>\n<title>{n} ({s:,} samples, {s / total * 100:.2f}%)</title>"
        f'<rect x="{x:.1f}" y="{500 - 16 * d}" width="{s / total * 1000:.1f}" height="15.0" />\n</g>\n'
        for n, d, x, s in rows
    )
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
    # поток MQTTAsync_send (300) вызывает функцию MQTTAsync_send (200), а та — себя же (100): сумма кадров 600, а вес 300
    FRAMES = [
        ("MQTTAsync_send", 1, 0.0, 300),
        ("MQTTAsync_send", 2, 0.0, 200),
        ("MQTTAsync_send", 3, 0.0, 100),
        ("aw_pool_&lt;0&gt;", 1, 300.0, 250),
        ("pthread_cond_wait", 2, 300.0, 100),
        ("aw_pool_&lt;1&gt;", 1, 550.0, 150),
        ("pthread_cond_wait", 2, 550.0, 50),
    ]

    def test_names_without_nested_double_count_and_self(self):
        out = flamegraph.top(_svg(self.FRAMES), grep="MQTT|pthread")
        # incl 300, не 600 (сумма кадров); self — по 100 у каждого уровня (300−200, 200−100, 100)
        self.assertIn("incl  30.00%  self  30.00%  ×3    MQTTAsync_send", out)
        self.assertIn("incl  15.00%  self  15.00%  ×2    pthread_cond_wait", out)  # два стека — складываются
        self.assertIn("self сумма 45.00%", out)

    def test_roots_are_threads_grouped(self):
        out = flamegraph.top(_svg(self.FRAMES), mode="roots")
        self.assertIn("40.00%  aw_pool_<*>", out)  # html-сущности раскрыты, номер сведён
        self.assertIn("30.00%  MQTTAsync_send", out)
        self.assertNotIn("pthread_cond_wait", out)  # не поток

    def test_compare_in_shares_of_root(self):
        a = _svg([("pthread_cond_wait", 1, 0.0, 100), ("ACCPlanner", 1, 100.0, 50)])
        b = _svg([("pthread_cond_wait", 1, 0.0, 400), ("aw_da_&lt;0&gt;", 1, 400.0, 100)], total=2000)
        out = flamegraph.compare(a, b)
        self.assertIn("10.00% →   20.00%  (+10.00 п.п.)  pthread_cond_wait", out)  # длины разные — в долях
        self.assertIn("(-5.00 п.п.)  ACCPlanner", out)
        self.assertIn("(+5.00 п.п.)  aw_da_<0>", out)
        self.assertIn("(+5.00 п.п.)  aw_da_<*>", flamegraph.compare(a, b, mode="roots"))

    def test_not_a_flamegraph(self):
        path = os.path.join(tempfile.mkdtemp(), "x.svg")
        with open(path, "w") as f:
            f.write("<svg/>")
        with self.assertRaises(ValueError):
            flamegraph.top(path)


if __name__ == "__main__":
    unittest.main()
