"""bagread._shadow: params.json рекордера со списками в config.variables → строки, сегменты — ссылками."""

import json
import tempfile
import unittest
from pathlib import Path

from orchestrator.core.services.bags.read import _shadow


class TestShadow(unittest.TestCase):
    def test_lists_become_first_item(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            bag = root / "BAG_X"
            (bag / "__topic").mkdir(parents=True)
            (bag / "params.json").write_text(
                json.dumps(
                    {"config": {"variables": {"ZMQ_ADCU_HOST": ["tcp://a:5554", "tcp://a:6554"], "PLAIN": "x", "N": 5}}}
                )
            )
            sroot = Path(_shadow(root, "BAG_X"))
            p = json.loads((sroot / "BAG_X" / "params.json").read_text())
            self.assertEqual(p["config"]["variables"], {"ZMQ_ADCU_HOST": "tcp://a:5554", "PLAIN": "x", "N": "5"})
            self.assertTrue((sroot / "BAG_X" / "__topic").is_symlink())
            # исходный params не тронут
            self.assertIsInstance(
                json.loads((bag / "params.json").read_text())["config"]["variables"]["ZMQ_ADCU_HOST"], list
            )


if __name__ == "__main__":
    unittest.main()
