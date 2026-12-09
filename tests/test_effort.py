"""reasoning_effort модели по типу хода (26.11: рассуждения 30–62% сессии, шаблон модели по умолчанию — xhigh)."""

import unittest

from orchestrator.core.services.engines.opencode import OpencodeService, turn_kind


class Effort(unittest.TestCase):
    def test_turn_kind_from_trace_name(self):
        self.assertEqual(turn_kind("/t/oc-review-full-20728edf-1.jsonl"), "review-full")
        self.assertEqual(turn_kind("/t/oc-implement-finish-abc12345.jsonl"), "implement-finish")
        self.assertEqual(turn_kind("/t/oc-taskred-ADAS-55323-x.jsonl"), "taskred")
        self.assertEqual(turn_kind(""), "")
        self.assertEqual(turn_kind("/t/build-navigation-1.log"), "")

    def test_variant_by_kind_then_agent_then_default(self):
        o = OpencodeService(effort={"default": "medium", "review-full": "xhigh", "implement": "low", "orc-chat": "low"})
        m = o._model(None)
        self.assertTrue(o._with_effort(m, "orc-reader", None, "/t/oc-review-full-1a2b3c4d.jsonl").endswith("#xhigh"))
        self.assertTrue(o._with_effort(m, "orc-dev", None, "/t/oc-implement-finish-1a2b3c4d.jsonl").endswith("#low"))
        self.assertTrue(o._with_effort(m, "orc-chat", None, "").endswith("#low"))
        self.assertTrue(o._with_effort(m, "orc-reader", None, "/t/oc-triage-1a2b3c4d.jsonl").endswith("#medium"))
        self.assertTrue(o._with_effort(m, "orc-dev", "xhigh", "/t/oc-implement-1a2b3c4d.jsonl").endswith("#xhigh"))

    def test_no_table_no_variant(self):
        o = OpencodeService()
        self.assertEqual(o._with_effort(o._model(None), "orc-dev", None, "/t/oc-fix-1a2b3c4d.jsonl"), o._model(None))
        self.assertEqual(o._with_effort("p/m#low", "orc-dev", "xhigh"), "p/m#low")  # вариант уже в модели


class OwnConfigDir(unittest.TestCase):
    """26.11: свой каталог конфига opencode оркестратора — ~/.config/opencode на хосте для ручной работы."""

    def test_xdg_only_when_own_config_exists(self):
        import os
        import tempfile
        from unittest import mock

        from orchestrator.core.services.engines import opencode as O
        from orchestrator.core.services.engines import opencode_server as S

        d = tempfile.mkdtemp()
        with mock.patch.object(S, "ORC_XDG", d):
            self.assertEqual(S.xdg_env(), {})  # нет своего opencode.json — как раньше
            self.assertNotIn("XDG_CONFIG_HOME", O._env("/tmp"))
            os.makedirs(os.path.join(d, "opencode"))
            open(os.path.join(d, "opencode", "opencode.json"), "w").write("{}")
            self.assertEqual(S.config_dir(), os.path.join(d, "opencode"))
            data, shared = tempfile.mkdtemp(), tempfile.mkdtemp()
            with mock.patch.object(S, "ORC_DATA", data), mock.patch.object(S, "SHARED_DATA", shared):
                import sqlite3

                os.makedirs(os.path.join(shared, "opencode", "snapshot"))
                with sqlite3.connect(os.path.join(shared, "opencode", "opencode.db")) as c:
                    c.execute("create table session (id text)")
                    c.execute("insert into session values ('ses_1')")
                env = O._env("/tmp")
                self.assertEqual(env["XDG_CONFIG_HOME"], d)
                self.assertEqual(env["XDG_DATA_HOME"], data)  # сессии демона — не в общих данных opencode web
                with sqlite3.connect(os.path.join(data, "opencode", "opencode.db")) as c:
                    self.assertEqual(c.execute("select id from session").fetchall(), [("ses_1",)])  # перенесены
                self.assertTrue(os.path.isdir(os.path.join(data, "opencode", "snapshot")))
                with sqlite3.connect(os.path.join(shared, "opencode", "opencode.db")) as c:
                    c.execute("insert into session values ('ses_web')")
                S.data_home()
                with sqlite3.connect(os.path.join(data, "opencode", "opencode.db")) as c:
                    self.assertEqual(len(c.execute("select id from session").fetchall()), 1)  # копия — один раз


if __name__ == "__main__":
    unittest.main()
