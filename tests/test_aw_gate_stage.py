"""Гейт формулы AW до push — по ступени задачи (21.11 ADAS-55323: на ступени контракта гейт требовал переезд ноды,
ход «доделай» сделал ступень 2 и сломал сборку)."""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents import task as T
from orchestrator.core.ledger import Ledger
from orchestrator.core.services import units
from orchestrator.core.services.aw import migration as aw_migration
from orchestrator.tests._task_patch import patch_task

ITEMS = [
    {"id": "contract", "ok": True, "detail": ""},
    {"id": "contract_bus", "ok": False, "detail": "вход не через адаптер"},
    {"id": "criterion", "ok": False, "detail": "AW-ноды нет"},
    {"id": "aw_param", "ok": False, "detail": "нет параметра aw"},
]


class TestGateStage(unittest.TestCase):
    def gate(self, stage):
        led = Ledger(os.path.join(tempfile.mkdtemp(), "l.db"))
        units.put(led, "ADAS-1", "aw", {"node": "gnss_node", **({"stage": stage} if stage else {})})
        ctx = SimpleNamespace(ledger=led, log=SimpleNamespace(info=lambda *a: None))
        with (
            patch_task("stage_all"),
            mock.patch.object(T.subprocess, "run", return_value=SimpleNamespace(stdout="abc")),
            mock.patch.object(aw_migration, "passport", return_value={"node": "gnss_node"}),
            mock.patch.object(aw_migration, "formula_gate", return_value=ITEMS),
            mock.patch.object(aw_migration, "Src"),
        ):
            return T.aw_gate_local(ctx, "ADAS-1", aw_migration.PROJECT, "/wt")

    def test_contract_stage_checks_only_the_contract(self):
        g = self.gate("contract")
        self.assertIn("contract_bus", g)
        self.assertNotIn("criterion", g)
        self.assertNotIn("aw_param", g)

    def test_no_stage_checks_everything(self):
        g = self.gate("")
        self.assertIn("criterion", g)
        self.assertIn("aw_param", g)


if __name__ == "__main__":
    unittest.main()
