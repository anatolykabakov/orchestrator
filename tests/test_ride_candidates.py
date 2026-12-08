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
        ctx = SimpleNamespace(
            ledger=led, dry_run=False, services=SimpleNamespace(gitlab=gl), log=SimpleNamespace(info=lambda *a: None)
        )
        units.put(led, "A-1", "ride", {"want": True, "mr": {"id": "g/a!1"}}, dry=False)
        units.put(led, "A-2", "ride", {"want": True, "mr": {"id": "g/a!2"}}, dry=False)
        self.assertEqual([c["key"] for c in ride_bot.candidates(ctx, "2026.48.2")], ["A-2"])
        self.assertFalse(units.get(led, "A-1", "ride")["want"])


class NextPost(unittest.TestCase):
    """Просьба катать без поста — задание ride.merge с условием (пост с запасом, гейт при «когда будет готов»):
    раньше — пометка ride.want, которую разбирала выключенная джоба ride-bot (08.12)."""

    def _ctx(self, state="opened"):
        from unittest import mock

        led = Ledger(os.path.join(tempfile.mkdtemp(prefix="rn_"), "l.sqlite3"))
        gl = SimpleNamespace(mr_state=lambda p, i: {"state": state})
        self.p = {"key": "A-1", "mr": {"id": "g/a!1"}, "when_ready": False}
        patch = mock.patch.object(ride_bot, "latest_post", return_value=None)
        self.post = patch.start()
        self.addCleanup(patch.stop)
        return SimpleNamespace(ledger=led, dry_run=False, services=SimpleNamespace(gitlab=gl))

    def test_waits_for_post_then_takes_it(self):
        from orchestrator.core.errors import Later

        ctx = self._ctx()
        with self.assertRaises(Later) as e:
            ride_bot._next_post(ctx, self.p)
        self.assertEqual(e.exception.wait_h, ride_bot.NEXT_WAIT_H)
        post = {"version": "2026.50.3", "ts": 0, "deadline": ""}
        self.post.return_value = post
        with mock_minutes(60):
            self.assertIs(ride_bot._next_post(ctx, self.p), post)

    def test_when_ready_waits_for_gate(self):
        from orchestrator.core.errors import Later

        ctx = self._ctx()
        self.post.return_value = {"version": "2026.50.3", "ts": 0, "deadline": ""}
        with mock_minutes(60), self.assertRaises(Later):
            ride_bot._next_post(ctx, {**self.p, "when_ready": True})
        units.put(ctx.ledger, "A-1", "ride", {"gate_green": 1.0}, dry=False)
        with mock_minutes(60):
            self.assertTrue(ride_bot._next_post(ctx, {**self.p, "when_ready": True}))

    def test_merged_mr_stops_waiting(self):
        self.assertIsNone(ride_bot._next_post(self._ctx("merged"), self.p))


def mock_minutes(left):
    from unittest import mock

    return mock.patch.object(ride_bot, "minutes_left", return_value=left)


if __name__ == "__main__":
    unittest.main()
