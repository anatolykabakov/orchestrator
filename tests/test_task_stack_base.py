"""24.11 ADAS-52774: база цепочки — только ОТКРЫТЫЙ MR; смерженный (ветка удалена) — от дефолтной ветки."""

import unittest
from types import SimpleNamespace

from orchestrator.agents import task as T


class StackBase(unittest.TestCase):
    def _ctx(self, mr):
        gl = SimpleNamespace(get_mr=lambda ref: mr)
        return SimpleNamespace(services=SimpleNamespace(gitlab=gl), log=SimpleNamespace(info=lambda *a: None))

    def test_merged_base_is_ignored(self):
        mr = {"id": "g/nav!418", "project": "g/nav", "branch": "ADAS-52713/x", "mine": True, "state": "merged"}
        steps = [{"repo": "g/nav", "base": "g/nav!418", "base_uses": "scripts/x.sh:run"}]
        self.assertEqual(T.stack_base(self._ctx(mr), "g/nav", steps), {})

    def test_open_base_is_used(self):
        mr = {
            "id": "g/nav!420",
            "project": "g/nav",
            "branch": "orc/A-1",
            "mine": True,
            "state": "opened",
            "web_url": "u",
        }
        steps = [{"repo": "g/nav", "base": "g/nav!420", "base_uses": "scripts/x.sh:run"}]
        self.assertEqual(T.stack_base(self._ctx(mr), "g/nav", steps)["branch"], "orc/A-1")


if __name__ == "__main__":
    unittest.main()
