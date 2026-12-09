"""Поиск по коду всех реп группы (MCP gitlab_grep group=…): «какие функции публикуют строками» (20.11, бот
писал «репо функций закрыты» — доступ был, инструмента не было)."""

import unittest

from orchestrator.core.services.gitlab_api.files import RepoFilesMixin


class _Cli:
    def json(self, method, path, body=None):
        if "/groups/" in path:
            return [{"path_with_namespace": "g/sfs"}, {"path_with_namespace": "g/ahb"}]
        if "g%2Fahb" in path:
            raise RuntimeError("403")
        return [{"path": "src/node.cpp", "startline": 7, "data": "CreatePublisher(x)"}]


class _Gl(RepoFilesMixin):
    cli = _Cli()

    @staticmethod
    def _enc(p):
        return p.replace("/", "%2F")


class TestGroupGrep(unittest.TestCase):
    def test_grep_over_group_skips_inaccessible(self):
        self.assertEqual(_Gl().group_projects("g"), ["g/ahb", "g/sfs"])
        self.assertEqual(_Gl().group_grep("g", "CreatePublisher"), [("g/sfs", "src/node.cpp", 7, "CreatePublisher(x)")])


class TestAwInventory(unittest.TestCase):
    def test_legacy_vs_typed_src_vs_tests(self):
        from orchestrator.core.services.aw import inventory as inv

        class G:
            live = False

            def grep(self, project, query, ref, limit):
                data = {
                    "CreatePublisher": [
                        ("src/node.cpp", 10, "a_ = CreatePublisher(t, P::MQTT); b_ = CreatePublisher(u, P::ITC);"),
                        ("tests/node_test.cpp", 5, "CreatePublisher(t, P::ITC)"),
                    ],
                    "CreateTypedPublisher": [("src/x.cpp", 3, "CreateTypedPublisher<Pod>(t, P::MQTT)")],
                    "Protocol::MQTT": [("src/node.cpp", 11, "Protocol::MQTT")],
                }
                return data.get(query, [])

        row = inv.scan_project(G(), "g/sfs")
        self.assertEqual(row["src"], {"legacy": 2, "typed": 1, "mqtt": 1})
        self.assertEqual(row["tests"], {"legacy": 1})
        self.assertEqual(row["where"], ["src/node.cpp:10"])
        self.assertIsNone(inv.scan_project(type("E", (), {"grep": lambda *a: [], "live": False})(), "g/empty"))
        self.assertIn("g/sfs | 2 | 1 | 1 | 0 | 1 | src/node.cpp:10", inv.render({"rows": [row], "groups": ["g"]}))


if __name__ == "__main__":
    unittest.main()
