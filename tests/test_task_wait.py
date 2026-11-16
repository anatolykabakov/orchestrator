"""task_wait: needs с MR → ожидание; все влиты → продолжение в очередь; закрыт без мержа → к тебе."""

import json
import unittest
from types import SimpleNamespace

from orchestrator.agents.care import task_wait as TW
from orchestrator.core.ledger import Ledger


class _Ctx(SimpleNamespace):
    def report(self, key, text, once=None):
        self.reports.append((key, text))


def _ctx(states):
    gl = SimpleNamespace(mr_state=lambda proj, iid: {"state": states[f"{proj}!{iid}"]})
    return _Ctx(
        ledger=Ledger(":memory:"),
        dry_run=False,
        services=SimpleNamespace(gitlab=gl),
        reports=[],
        run_id="r",
        log=SimpleNamespace(info=lambda *a, **k: None),
    )


class TestTaskWait(unittest.TestCase):
    def test_refs_only_full_paths(self):
        self.assertEqual(
            TW.refs("ждём мержа adas/adas-spec!159 и adas/x/lmb!182, ещё !5 и adas/adas-spec!159"),
            ["adas/adas-spec!159", "adas/x/lmb!182"],
        )

    def test_all_merged_resumes_once(self):
        ctx = _ctx({"adas/adas-spec!159": "merged"})
        self.assertEqual(TW.remember(ctx, "ADAS-1", "после мержа adas/adas-spec!159"), ["adas/adas-spec!159"])
        items = TW.select(ctx, None)
        self.assertEqual(items[0]["key"], "ADAS-1")
        out = TW.check(ctx, items[0])
        self.assertTrue(out["resumed"])
        row = ctx.ledger.work_items("queued")[0]
        self.assertEqual(row["kind"], TW.RESUME_KIND)
        self.assertIn("adas/adas-spec!159", json.loads(row["payload"])["request"])
        self.assertEqual(TW.select(ctx, None), [])  # ожидание снято

    def test_still_open_waits_closed_reports(self):
        ctx = _ctx({"a/b!1": "opened", "a/c!2": "closed"})
        TW.remember(ctx, "ADAS-2", "ждём a/b!1")
        self.assertEqual(TW.check(ctx, TW.select(ctx, None)[0])["waiting"], ["a/b!1"])
        TW.remember(ctx, "ADAS-2", "ждём a/c!2")
        out = TW.check(ctx, TW.select(ctx, None)[0])
        self.assertEqual(out["closed"], ["a/c!2"])
        self.assertTrue(any("закрыт без мержа" in t for _, t in ctx.reports))

    def test_needs_without_mr_clears_wait(self):
        ctx = _ctx({})
        TW.remember(ctx, "ADAS-3", "ждём a/b!1")
        TW.remember(ctx, "ADAS-3", "уточнить у владельца")
        self.assertEqual(TW.select(ctx, None), [])


if __name__ == "__main__":
    unittest.main()
