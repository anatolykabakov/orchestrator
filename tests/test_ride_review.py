"""Разбор бегов наката по задачам (care/ride_review): правки — в MR, правок нет — последний гейт."""

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents.care import open_items
from orchestrator.agents.care import ride_review as RR
from orchestrator.agents.care import task_review
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.services import units

BAG = "BAG_2026_11_19_09_00_00"
MR = {"id": "g/adcu!2918", "project": "g/adcu", "title": "RC на AW", "branch": "orc/ADAS-1", "target": "master"}


class TestRideReview(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        self.reports = []
        units.put(self.led, "ADAS-1", "ride", {"mr": MR, "desc": "RC на AW", "done": ["2026.47.4"]})
        units.put(self.led, "ADAS-2", "ride", {"mr": {**MR, "id": "g/adcu!1"}, "done": ["2026.47.3"]})
        # ехала в 2026.47.4, но MR в накат не влили — в сборке бега её нет
        units.put(
            self.led,
            "ADAS-3",
            "ride",
            {"mr": {**MR, "id": "g/adcu!3"}, "done": ["2026.47.4"], "ride_mrs": {"2026.47.4": "g/adcu!2931"}},
        )
        self.state = {"2930": "merged", "2931": "opened"}
        units.put(
            self.led,
            "ADAS-1",
            "ride",
            {**units.get(self.led, "ADAS-1", "ride"), "ride_mrs": {"2026.47.4": "g/adcu!2930"}},
        )

    def ctx(self):
        c = Context(
            Settings({}),
            SimpleNamespace(
                opencode=object(),
                gitlab=SimpleNamespace(mr_state=lambda proj, iid: {"state": self.state.get(str(iid), "opened")}),
            ),
            self.led,
            Logger(quiet=True),
            dry_run=False,
            run_id="r",
        )
        c.report = lambda target, text, once="": self.reports.append(text)
        return c

    def queued(self):
        return [(w["kind"], w["key"]) for w in self.led.work_items("queued")]

    def test_bag_queues_only_tasks_of_its_ride(self):
        with mock.patch.object(RR, "ride_versions", return_value=["2026.47.4"]):
            self.assertEqual(RR.queue_reviews(self.ctx(), BAG), ["ADAS-1"])
            self.assertEqual(self.queued(), [(RR.KIND, f"ADAS-1@{BAG}")])

    def test_bag_not_uploaded_is_retried(self):
        with mock.patch.object(RR, "ride_versions", return_value=None):
            self.assertEqual(RR.one(self.ctx(), {"bag": BAG}), {"bag": BAG, "queued": None})
        self.assertFalse(self.led.done("ride_review_bag", BAG))
        with mock.patch.object(RR, "ride_versions", return_value=[]):
            RR.one(self.ctx(), {"bag": BAG})
        self.assertTrue(self.led.done("ride_review_bag", BAG))

    def _run(self, answer):
        with (
            mock.patch("orchestrator.services.bag_smoke.smoke", return_value="паспорт"),
            mock.patch("orchestrator.services.bagread.env_root", return_value="/r"),
            mock.patch.object(RR.work, "turn", return_value=(answer, "s")),
        ):
            return RR.run(self.ctx(), {"unit": "ADAS-1", "bag": BAG, "version": "2026.47.4"})

    def test_findings_go_to_the_mr(self):
        r = self._run(
            {"verdict": "fix", "summary": "s", "findings": [{"mr": "g/adcu!2918", "what": "w", "evidence": "e"}]}
        )
        self.assertEqual(r["findings"], 1)
        work = [w for w in self.led.work_items("queued") if w["kind"] == task_review.WORK_KIND]
        self.assertEqual(len(work), 1)
        payload = json.loads(work[0]["payload"])
        self.assertEqual(payload["mr"]["id"], "g/adcu!2918")
        self.assertIn(BAG, payload["tasks"][0][1]["task"])

    def test_clean_ride_is_the_last_gate(self):
        self._run({"verdict": "clean", "summary": "ок"})
        merge = [p for p in open_items.items(self.led, "ADAS-1") if p["kind"] == "merge"]
        self.assertEqual([p["ref"] for p in merge], ["g/adcu!2918"])
        self.assertTrue(any("последний гейт" in t for t in self.reports))
        self.assertEqual(units.get(self.led, "ADAS-1", "ride_review")[BAG]["verdict"], "clean")

    def test_unclear_goes_to_me(self):
        self._run({"verdict": "unclear", "summary": "нода не работала"})
        self.assertTrue(any("❗ к тебе" in t for t in self.reports))

    def test_unparsed_answer_retries(self):
        with self.assertRaises(RuntimeError):
            self._run("не json")


if __name__ == "__main__":
    unittest.main()
