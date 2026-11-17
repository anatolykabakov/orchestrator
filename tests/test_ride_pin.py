"""Пин пакета в накатную ветку adcu (inbox/ride_pin): разбор просьбы, правка conanfile, зависимые пины из Overrides
conan, отказ fix для накатной ветки (17.11: «закинь LMB@mr-182 в ветку из поста» ушло правкой в !182)."""

import unittest
from unittest import mock

from orchestrator.agents.inbox import mm as MM
from orchestrator.agents.inbox import ride_pin as RP
from orchestrator.core import autonomy

CONANFILE = """
class Adcu(ConanFile):
    def requirements(self):
        self.requires("appware/2.7.0@atom/stable")
        self.requires("adas-spec/1.26.5@atom/stable", override=True)
        self.requires('local_map_builder/0.4.14@atom/stable')
"""

# вывод generate_conan_lockfile (conan 2) после пина LMB@mr-182 — ветка 2026.47.2, 17.11
LOG = """======== Computing dependency graph ========
Overrides
    zeromq/4.3.4: ['zeromq/4.3.5']
    adas-spec/1.26.5@atom/stable#fe67ef7c: [None, 'adas-spec/1.26.5@atom/stable#fe67ef7c']
    paho-mqtt-cpp/1.5.3-atom2@thirdparty/stable: ['paho-mqtt-cpp/1.5.3-atom1@thirdparty/stable#cd1ed503']
    adas-spec/1.26.3@atom/stable: ['adas-spec/1.26.5@atom/stable']
    adas-spec/1.26.5-5-g5853c01@atom/mr-159: ['adas-spec/1.26.5@atom/stable#fe67ef7c']
    appware/2.3.0@atom/mr-77: ['appware/2.7.0@atom/stable#8e10220c']
Resolved version ranges
"""
BASE_LOG = """Overrides
    appware/2.3.0@atom/mr-77: ['appware/2.7.0@atom/stable#8e10220c']
"""


class TestParse(unittest.TestCase):
    def test_branch_and_refs(self):
        text = "@qwen закинь local_map_builder/0.4.14-8-g85ad024@atom/mr-182 в test/2026.47.2, только конанфайл"
        self.assertEqual(RP.branch_of("", text), "test/2026.47.2")
        self.assertEqual(RP.branch_of("ветка temp/da-ride.1."), "temp/da-ride.1")
        self.assertEqual(RP.branch_of("feature/test/x"), "")  # не накатная
        self.assertEqual(
            RP.refs_of(text + " и снова local_map_builder/0.4.14-8-g85ad024@atom/mr-182"),
            ["local_map_builder/0.4.14-8-g85ad024@atom/mr-182"],
        )

    def test_apply_replaces_only_pinned(self):
        new, done, missing = RP.apply(CONANFILE, ["local_map_builder/0.4.14-8-g85ad024@atom/mr-182", "foo/1@atom/x"])
        self.assertIn("'local_map_builder/0.4.14-8-g85ad024@atom/mr-182'", new)
        self.assertEqual(
            done, ["local_map_builder/0.4.14@atom/stable → local_map_builder/0.4.14-8-g85ad024@atom/mr-182"]
        )
        self.assertEqual(missing, ["foo/1@atom/x"])  # нового требования не добавляем
        self.assertEqual(RP.apply(new, ["local_map_builder/0.4.14-8-g85ad024@atom/mr-182"])[1], [])

    def test_dependent_pins_from_new_overrides(self):
        self.assertEqual(
            RP.overridden(LOG),
            ["adas-spec/1.26.5-5-g5853c01@atom/mr-159", "appware/2.3.0@atom/mr-77"],
        )
        # appware@mr-77 перебивался и до правки — не наш пакет его требует
        self.assertEqual(RP.dependent(LOG, CONANFILE, BASE_LOG), (["adas-spec/1.26.5-5-g5853c01@atom/mr-159"], []))
        pinned, _, _ = RP.apply(CONANFILE, ["adas-spec/1.26.5-5-g5853c01@atom/mr-159"])
        self.assertEqual(RP.dependent(LOG, pinned, BASE_LOG), ([], []))  # уже стоит

    def test_dependent_ambiguous(self):
        log = LOG + "Overrides\n    adas-spec/1.27.0-1-gaaaaaaa@atom/mr-170: ['adas-spec/1.26.5@atom/stable']\n"
        self.assertEqual(RP.dependent(log, CONANFILE, BASE_LOG)[0], [])
        self.assertEqual(len(RP.dependent(log, CONANFILE, BASE_LOG)[1]), 2)

    def test_autonomy_row(self):
        self.assertEqual(
            (autonomy.mode(None, "ride_pin", True), autonomy.mode(None, "ride_pin", False)), ("auto", "ask")
        )


class TestChat(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.ctx = mock.Mock()
        self.ctx.services.mattermost.thread = lambda root: [{"text": "Накатываем ветку test/2026.47.2 на машину"}]
        self.msg = {"post_id": "p1", "root_id": "r1", "channel_id": "c", "text": ""}
        self.patches = [
            mock.patch.object(MM, "_send", lambda ctx, msg, text: self.sent.append(text)),
            mock.patch.object(MM.core, "mark", lambda *a: None),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_fix_refused_for_ride_branch(self):
        msg = {**self.msg, "text": "@qwen закинь local_map_builder/0.4.14-8@atom/mr-182 в test/2026.47.2"}
        r = MM._take_fix(self.ctx, msg, "добавить пин в test/2026.47.2", {"mr": {"id": "x!182", "mine": True}})
        self.assertIn("refused", r)
        self.assertIn("накатная ветка", self.sent[0])

    def test_pin_branch_from_thread(self):
        msg = {**self.msg, "text": "@qwen закинь local_map_builder/0.4.14-8-g85ad024@atom/mr-182 в ветку из поста"}
        done = {"ok": True, "sha": "306ae495b", "done": ["a → b", "c → d"]}
        with mock.patch.object(RP, "pin", return_value=done) as pin:
            r = MM._take_pin(self.ctx, msg, "local_map_builder/0.4.14-8-g85ad024@atom/mr-182")
        pin.assert_called_once_with(
            self.ctx, "test/2026.47.2", ["local_map_builder/0.4.14-8-g85ad024@atom/mr-182"], ref=mock.ANY
        )
        self.assertEqual((r["pin"], r["sha"]), ("test/2026.47.2", "306ae495b"))
        self.assertIn("Закинул в `test/2026.47.2`", self.sent[0])
        self.assertIn("- `c → d`", self.sent[0])

    def test_pin_action_parsed(self):
        _, acts, bad = MM.actions('Закину.\n```json\n{"actions": [{"pin": "test/2026.47.2 lmb/1@atom/mr-1"}]}\n```')
        self.assertEqual((acts, bad), ([{"pin": "test/2026.47.2 lmb/1@atom/mr-1"}], False))
