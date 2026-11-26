"""24.11: смерженный MR с пометкой «катать» не идёт в накат (adcu!2918 уже был в ветке наката от master)."""

import os
import tempfile
import unittest
from types import SimpleNamespace

from orchestrator.agents.care.ride import ride_bot
from orchestrator.core.ledger import Ledger
from orchestrator.services import units


class Candidates(unittest.TestCase):
    def test_merged_mr_dropped_and_unmarked(self):
        led = Ledger(os.path.join(tempfile.mkdtemp(prefix="rc_"), "l.sqlite3"))
        states = {"g/a!1": "merged", "g/a!2": "opened"}
        gl = SimpleNamespace(mr_state=lambda p, i: {"state": states[f"{p}!{i}"]})
        ctx = SimpleNamespace(ledger=led, dry_run=False, services=SimpleNamespace(gitlab=gl),
                              log=SimpleNamespace(info=lambda *a: None))
        units.put(led, "A-1", "ride", {"want": True, "mr": {"id": "g/a!1"}}, dry=False)
        units.put(led, "A-2", "ride", {"want": True, "mr": {"id": "g/a!2"}}, dry=False)
        self.assertEqual([c["key"] for c in ride_bot.candidates(ctx, "2026.48.2")], ["A-2"])
        self.assertFalse(units.get(led, "A-1", "ride")["want"])


if __name__ == "__main__":
    unittest.main()
