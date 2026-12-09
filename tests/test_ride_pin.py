"""Пин пакета в накатную ветку adcu (agents/ride/ride_pin): разбор просьбы, правка conanfile, зависимые пины из Overrides
conan, отказ fix для накатной ветки (17.11: «закинь LMB@mr-182 в ветку из поста» ушло правкой в !182)."""

import unittest
from dataclasses import replace
from unittest import mock

from orchestrator.agents.shared.capabilities import Call
from orchestrator.agents.chat import actions as A
from orchestrator.agents.chat import mm_context
from orchestrator.agents.shared import status
from orchestrator.agents.ride import ride_pin as RP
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
        self.assertEqual(RP.branch_of("https://gl/adcu/-/tree/test/2026.47.2"), "test/2026.47.2")  # пост бота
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
            mock.patch.object(A.status, "say", lambda ctx, to, text: self.sent.append(text)),
            mock.patch.object(A.inbox, "mark", lambda *a: None),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_fix_refused_for_ride_branch(self):
        msg = {**self.msg, "text": "@qwen закинь local_map_builder/0.4.14-8@atom/mr-182 в test/2026.47.2"}
        c = Call(arg="добавить пин в test/2026.47.2", to=status.mm(msg), text=msg["text"])
        r = A._take_fix(self.ctx, replace(c, tgt={"mr": {"id": "x!182", "mine": True}}))
        self.assertIn("refused", r)
        self.assertIn("накатная ветка", self.sent[0])

    def test_pin_branch_from_thread(self):
        msg = {**self.msg, "text": "@qwen закинь local_map_builder/0.4.14-8-g85ad024@atom/mr-182 в ветку из поста"}
        done = {"ok": True, "sha": "306ae495b", "done": ["a → b", "c → d"]}
        with mock.patch.object(RP, "pin", return_value=done) as pin:
            arg = "local_map_builder/0.4.14-8-g85ad024@atom/mr-182"
            r = A._take_pin(self.ctx, Call(arg=arg, to=status.mm(msg), text=msg["text"]))
        pin.assert_called_once_with(
            self.ctx, "test/2026.47.2", ["local_map_builder/0.4.14-8-g85ad024@atom/mr-182"], ref=mock.ANY
        )
        self.assertEqual((r["pin"], r["sha"]), ("test/2026.47.2", "306ae495b"))
        self.assertIn("Закинул в `test/2026.47.2`", self.sent[0])
        self.assertIn("- `c → d`", self.sent[0])

    def test_pin_action_parsed(self):
        _, acts, bad = A.actions('Закину.\n```json\n{"actions": [{"pin": "test/2026.47.2 lmb/1@atom/mr-1"}]}\n```')
        self.assertEqual((acts, bad), ([{"pin": "test/2026.47.2 lmb/1@atom/mr-1"}], False))


class TestFacts(unittest.TestCase):
    def test_previous_ride(self):
        rides = ["test/2026.46.4", "test/2026.46.2-appware-2.7", "test/2026.47.2", "test/2026.47.10", "test/2025.52.1"]
        self.assertEqual(RP.previous(rides, "test/2026.47.2"), "test/2026.46.4")
        self.assertEqual(RP.previous(rides, "test/2026.47.10"), "test/2026.47.2")  # числа, не строки
        self.assertEqual(RP.previous(rides, "temp/x"), "")

    def test_pin_diff_and_render(self):
        master = (
            CONANFILE.replace("appware/2.7.0", "appware/2.8.0")
            + '        self.requires("navigation/0.16.0@atom/stable")\n'
        )
        ride, _, _ = RP.apply(CONANFILE, ["local_map_builder/0.4.14-8-g85ad024@atom/mr-182"])
        diff = RP.pin_diff(master, ride)
        self.assertEqual(
            diff,
            [
                "appware: 2.8.0@atom/stable → 2.7.0@atom/stable",
                "local_map_builder: 0.4.14@atom/stable → 0.4.14-8-g85ad024@atom/mr-182",
                "navigation: 0.16.0@atom/stable → убран",
            ],
        )
        text = RP.render_facts(
            "test/2026.47.2",
            ["306ae495b pin"],
            ["7871677 DA aw"] * 20,
            diff,
            "",
            [],
            ["!2914 ivan.shevtsov: parking_node 5.1.0 — конфликт с веткой"],
        )
        self.assertIn("Коммиты master, которых нет в ветке (20) — в накат НЕ попадут", text)
        self.assertIn("- … ещё 5", text)
        self.assertIn("Открытые MR в ветку (ещё НЕ влиты — их изменений в ветке нет):\n- !2914", text)
        self.assertNotIn("прошлый накат", text)

    def test_chat_prompt_gets_facts_from_thread_root(self):
        ctx = mock.Mock()
        ctx.services.mattermost.thread = lambda root: [
            {"text": "🤖 **Сборка на накат (2026.47.2)** Ветка: https://gl/adcu_soc_sw/-/tree/test/2026.47.2"},
            {"text": "@qwen сделай саммари по изменению в ветке"},
        ]
        msg = {"post_id": "p2", "root_id": "r1", "text": "@qwen сделай саммари"}
        with mock.patch.object(RP, "facts", return_value="# НАКАТНАЯ ВЕТКА test/2026.47.2") as facts:
            self.assertEqual(mm_context.ride_facts(ctx, msg, "сделай саммари"), "# НАКАТНАЯ ВЕТКА test/2026.47.2\n\n")
        facts.assert_called_once_with(ctx, "test/2026.47.2")
        with mock.patch.object(RP, "facts") as facts:
            self.assertEqual(mm_context.ride_facts(ctx, {**msg, "root_id": "", "post_id": "r1"}, "что нового"), "")
        facts.assert_not_called()


class TestRideWorks(unittest.TestCase):
    """18.11: накат — работами (тикет: MR adcu + MR пакетов в любых репах), один собранный коммит от master."""

    def test_works_group_and_clash(self):
        from types import SimpleNamespace

        from orchestrator.agents.ride import ride_works as RP
        from orchestrator.core.ledger import Ledger
        from orchestrator.core.services import units

        def mr(pid, iid, key, status="success", **kw):
            return {
                "id": f"{pid}!{iid}",
                "project": pid,
                "iid": iid,
                "mine": True,
                "draft": False,
                "sha": f"s{iid}",
                "has_conflicts": False,
                "pipeline": {"status": status},
                "title": f"{key}: x",
                **kw,
            }

        adcu = "adas/mw/adcu/adcu_soc_sw"
        mrs = [
            mr("g/lmb", 182, "ADAS-1", status="manual"),  # кросс-репо: LMB + adas-spec одной работы
            mr("g/spec", 159, "ADAS-1"),
            mr("g/lmb", 150, "ADAS-2"),  # тот же пакет в другой работе — конфликт
            mr(adcu, 7, "ADAS-3"),  # AW-задача: гейт не зелёный — ждёт
            mr(adcu, 8, "ADAS-4"),
            mr("g/dms", 4, "ADAS-5", draft=True),
            mr("g/other", 5, "ADAS-6"),  # adcu этот пакет не пинует
        ]
        pubs = {
            "g/lmb!182": [{"ref": "local_map_builder/0.4.14-8-g85ad024@atom/mr-182"}],
            "g/spec!159": [{"ref": "adas-spec/1.26.5-5-g5853c01@atom/mr-159"}],
            "g/lmb!150": [{"ref": "local_map_builder/0.4.14-13-gc460602@atom/mr-150"}],
            "g/other!5": [{"ref": "other/1.0.0@atom/mr-5"}],
        }
        gl = SimpleNamespace(open_mrs=lambda _p=None: mrs, published=lambda mid, names: pubs.get(mid, []))
        led = Ledger()
        units.put(led, "ADAS-3", "aw", {"gate": "drift"})
        ctx = SimpleNamespace(
            services=SimpleNamespace(gitlab=gl),
            settings=SimpleNamespace(get=lambda k, d=None: d),
            ledger=led,
            dry_run=False,
        )
        conanfile = '"local_map_builder/0.4.14@atom/stable"\n"adas-spec/1.26.5@atom/stable"\n'
        ws = RP.works(ctx, conanfile)
        self.assertEqual(sorted(ws), ["ADAS-1", "ADAS-2", "ADAS-4"])
        mrs.append(mr("g/navigation", 418, "ADAS-1", status="running"))  # пакет работы ещё не опубликован
        conanfile += '"navigation/0.16.0@atom/stable"\n'
        self.assertNotIn("ADAS-1", RP.works(ctx, conanfile))  # без него работа неполная — ждёт
        self.assertIn("418", RP.works(ctx, conanfile, include_blocked=True)["ADAS-1"]["blocked"])
        mrs.pop()
        conanfile = conanfile.replace('"navigation/0.16.0@atom/stable"\n', "")
        self.assertEqual(
            sorted(RP.refs_of(ws["ADAS-1"])),
            [
                "adas-spec/1.26.5-5-g5853c01@atom/mr-159",
                "local_map_builder/0.4.14-8-g85ad024@atom/mr-182",
            ],
        )
        self.assertEqual(ws["ADAS-4"]["adcu"]["iid"], 8)
        self.assertEqual(RP.clashes(ws), {"local_map_builder": ["ADAS-1", "ADAS-2"]})
