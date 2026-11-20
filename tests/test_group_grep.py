"""Поиск по коду всех реп группы (MCP gitlab_grep group=…): «какие функции публикуют строками» (20.11, бот
писал «репо функций закрыты» — доступ был, инструмента не было)."""

import unittest

from orchestrator.services.gitlab_api.files import RepoFilesMixin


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


if __name__ == "__main__":
    unittest.main()
