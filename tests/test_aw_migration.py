"""AW-миграция atom_app (ROADMAP ADAS-52330): разбор легаси-цикла, паспорт и гейт ноды, статус и эпики; накатный бот
(пост → кандидаты → слияние с проверками «сборка» и «чужое не тронуто»); чек-лист заезда и разбор бэга; гейт в
open_items и jira_close."""

import contextlib
import os
import re
import subprocess
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.tests._stubs import gitlab as stub_gitlab
from orchestrator.agents.shared.capabilities import Call
from orchestrator.agents.chat import actions as ACT
from orchestrator.agents.tickets import close as CL
from orchestrator.agents import open_items as OI
from orchestrator.agents.open_items import one as OI1
from orchestrator.agents.open_items import aw as OIA
from orchestrator.agents.ride import ride_bot as RB
from orchestrator.agents.ride import ride_checklist as RC
from orchestrator.agents.ride import ride_pin as RP
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.core.services.aw import migration as A
from orchestrator.core.services import units

MAIN = """
namespace detail {
void PushData(Node& node, int x) { node->PushData(x); }
}

void atomApptoCAN_node::makeNodes()
{
    makeNodeFromConfigOrDefault(confDoc, "rc", true, [this] () {
        this->rc_node = std::make_unique<rc::RCNode>();
    });
    makeNodeFromConfigOrDefault(confDoc, "dof", true, [this] () {
        this->dof_node = std::make_unique<dof::DOFNode>();
        this->dof_bridge_ = std::make_unique<atom::DofBridge>(em);
    });
    makeNodeFromConfigOrDefault(confDoc, "tsr", true, [this] () {
        this->tsr_node =
            std::make_unique<atom::tsr::AWNode>(ctx, cfg);
        this->aw_manager->AddNode(this->tsr_node.get());
    });
    makeNodeFromConfigOrDefault(confDoc, "alr", true, [this] () {
        this->alr_node = std::make_unique<alr::AlrNode>();
        this->aw_manager->AddNode(this->alr_node.get());
    });
    frame_manager_ = std::make_unique<FrameManager>();
}

void atomApptoCAN_node::Start()
{
    if (rc_node) { rc_node->Start(); }
    if (dof_node) { dof_node->Start(); }
    dof_node->PublishFusedObjectsTo(
        [this](const Fused& f) { dof_bridge_->Handle(f); }
    );
}

void atomApptoCAN_node::Process()
{
    detail::PushData(dof_node,
                     logger_, fvr_object_data, dof::DOFNode::ConvertSensorData<::adc23::FT_TDA4_FrontRadarObjectData>);
}

void atomApptoCAN_node::FT_DBC_VehicleData_Recv(const Data& data)
{
    if (rc_node)
    {
        rc_node->Handle_FT_DBC_VehicleData(data);
    }
    if (alr_node)
    {
        alr_node->Handle_FT_DBC_Chassis_TX_ADC(data);
    }
}
"""
ADAPTER = "void Handle(const ::adc23::FT_DBC_VehicleData& data);\nvoid Handle(const ::adc23::FT_TDA4_FrontRadarObjectData& d);"


class FakeSrc:
    def __init__(self, files: dict[str, str]):
        self.f = files

    def show(self, path):
        return self.f.get(path, "")

    def files(self, path):
        return [p for p in self.f if p.startswith(path.rstrip("/") + "/")]

    def dirs(self, path):
        return sorted(
            {"/".join(p.split("/")[:2]) for p in self.f if p.startswith(path.rstrip("/") + "/") and p.count("/") > 1}
        )

    def grep(self, pattern, path):
        import re

        return [p for p, t in self.f.items() if p.startswith(path) and re.search(pattern, t)]

    def sha(self):
        return "abc1234"


SRC = FakeSrc(
    {
        A.MAIN: MAIN,
        A.ADAPTER[0]: ADAPTER,
        f"{A.APP}/rc_node.h": 'class RCNode {\n void Pub() { publish("/assist/rc/state"); }\n std::thread t_; };',
        f"{A.APP}/rc_node.cpp": "",
        "app/x/tsr/tsr.h": "class AWNode : public atom::aw::node::Node {};",
        "tests/rc/test.cpp": "",
    }
)


class TestParse(unittest.TestCase):
    def test_nodes_calls_and_registration(self):
        n = A.nodes(MAIN)
        self.assertEqual(
            set(n), {"rc_node", "dof_node", "dof_bridge_", "tsr_node", "alr_node"}
        )  # frame_manager_ — не нода
        self.assertEqual(
            (n["rc_node"]["key"], n["rc_node"]["default"], n["rc_node"]["registered"]), ("rc", True, False)
        )
        self.assertTrue(n["tsr_node"]["registered"])
        self.assertEqual(
            [(c["method"], c["func"].split("::")[-1], c["kind"]) for c in n["rc_node"]["calls"]],
            [("Start", "Start", "lifecycle"), ("Handle_FT_DBC_VehicleData", "FT_DBC_VehicleData_Recv", "data")],
        )
        dof = [(c["method"], c["func"].split("::")[-1]) for c in n["dof_node"]["calls"]]
        self.assertIn(("PushData", "Process"), dof)  # detail::PushData(dof_node, …) через перенос строки
        self.assertEqual(n["dof_node"]["bridges"], ["dof_bridge_"])  # мост в аргументах вызова
        self.assertEqual(n["tsr_node"]["calls"], [])

    def test_passport_and_gate(self):
        p = A.passport(SRC, "RC", adapter=ADAPTER)
        self.assertEqual(p["var"], "rc_node")
        self.assertEqual(
            p["inputs"], [{"frame": "FT_DBC_VehicleData", "on_bus": True, "lines": [p["calls"][1]["line"]]}]
        )
        self.assertEqual((p["threads"], p["tests"], p["topics"]), (1, ["tests/rc"], ["/assist/rc/state"]))
        g = A.gate(p)
        self.assertEqual((g["ok"], g["verdict"], g["calls"]), (False, "legacy", 2))
        d = A.passport(SRC, "dof", adapter=ADAPTER)
        self.assertEqual([i["frame"] for i in d["inputs"]], ["FT_TDA4_FrontRadarObjectData"])
        self.assertIn("мост-шим удалён", "".join(i[0] for i in A.gate(d)["items"] if not i[1]))
        self.assertTrue(A.gate(A.passport(SRC, "tsr", adapter=ADAPTER))["ok"])
        self.assertEqual(A.gate(A.passport(SRC, "alr", adapter=ADAPTER))["verdict"], "tails")
        self.assertIn("🔴 легаси", A.render_passport(p))

    def test_status_and_epics(self):
        rows = A.status(MAIN)
        self.assertEqual([r["verdict"] for r in rows][-1], "migrated")
        epics = [
            {"key": "ADAS-1", "summary": "AW-миграция: RC", "status": "Backlog"},
            {"key": "ADAS-2", "summary": "AW-миграция: ALR", "status": "Готово"},
            {"key": "ADAS-3", "summary": "[ДУБЛЬ, не использовать] AW-миграция: RC", "status": "Canceled"},
        ]
        m = A.epic_map(rows, epics)
        self.assertEqual((m["rc_node"]["key"], m["alr_node"]["key"]), ("ADAS-1", "ADAS-2"))
        text = A.render_status(rows, "abc", m)
        self.assertIn("мигрировано 1 из 5", text)
        self.assertIn(
            "alr_node (AlrNode) «alr», ручных вызовов 1 — ADAS-2 [Готово] ⚠ эпик закрыт, а гейт красный", text
        )
        multi = A.epic_map(
            [
                {"var": "dfl_rscl_node", "key": "dfl_rscl", "class": "DFLNode"},
                {"var": "dfl_rmc_node", "key": "dfl_rmc", "class": "DFLNode"},
            ],
            [{"key": "ADAS-9", "summary": "AW-миграция: DFL", "status": "Backlog"}],
        )
        self.assertEqual(sorted(multi), ["dfl_rmc_node", "dfl_rscl_node"])


class TestForeign(unittest.TestCase):
    def test_only_mr_nodes_and_pins_change(self):
        cf = 'self.requires("lmb/1@atom/stable")\nself.requires("nav/1@atom/stable")\n'
        moved = MAIN.replace("rc_node->Handle_FT_DBC_VehicleData(data);", "")
        base = {"main": MAIN, "conanfile": cf}
        mr_head = {"main": moved, "conanfile": cf}
        self.assertEqual(RP.foreign_changes(base, mr_head, base, mr_head), [])  # меняется только rc_node — как в MR
        other = {
            "main": moved.replace("alr_node->Handle_FT_DBC_Chassis_TX_ADC(data);", ""),
            "conanfile": cf.replace("nav/1", "nav/2"),
        }
        got = RP.foreign_changes(base, other, base, mr_head)
        self.assertEqual(got, ["нода alr_node: меняется, а MR её не трогает", "пин nav: меняется, а MR его не трогает"])


def _git(cwd, *a):
    r = subprocess.run(["git", "-C", cwd, *a], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout


class TestRideWork(unittest.TestCase):
    """Работа одним коммитом прямо в ветку наката на живом git: проверки до push."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.origin = os.path.join(self.tmp, "origin")
        os.makedirs(os.path.join(self.origin, os.path.dirname(A.MAIN)))
        os.makedirs(os.path.join(self.origin, "conan"))
        _git(self.origin, "init", "-q", "-b", "master")
        _git(self.origin, "config", "user.email", "t@t")
        _git(self.origin, "config", "user.name", "t")
        self._write(MAIN, 'self.requires("nav/1@atom/stable")\n')
        _git(self.origin, "add", "-A")
        _git(self.origin, "commit", "-qm", "base")
        _git(self.origin, "branch", "test/2026.48.2")
        _git(self.origin, "checkout", "-qb", "orc/rc")
        self._write(
            MAIN.replace("rc_node->Handle_FT_DBC_VehicleData(data);", ""), 'self.requires("nav/1@atom/stable")\n'
        )
        _git(self.origin, "commit", "-qam", "rc: подписка вместо хендлера")
        _git(self.origin, "update-ref", "refs/merge-requests/3000/head", "orc/rc")
        _git(self.origin, "checkout", "-q", "master")
        self.wt = os.path.join(self.tmp, "wt")
        subprocess.run(["git", "clone", "-q", "-b", "test/2026.48.2", self.origin, self.wt], check=True)
        _git(self.wt, "config", "user.email", "t@t")
        _git(self.wt, "config", "user.name", "t")

    def _write(self, main, cf):
        with open(os.path.join(self.origin, A.MAIN), "w") as f:
            f.write(main)
        with open(os.path.join(self.origin, RP.CONANFILE), "w") as f:
            f.write(cf)

    def _ctx(self):
        git = SimpleNamespace(
            prepared_checkout=lambda project, branch: SimpleNamespace(path=self.wt, branch=branch, remote_sha=""),
            rev_parse=lambda path, ref: _git(path, "rev-parse", ref).strip(),
        )
        led = Ledger(os.path.join(self.tmp, "l.sqlite3"))
        return Context(
            Settings({}),
            SimpleNamespace(git=git, gitlab=stub_gitlab()),
            led,
            Logger(quiet=True),
            dry_run=False,
            run_id="r",
        )

    WORK = {"adcu": {"id": "adas/mw/adcu/adcu_soc_sw!3000", "iid": 3000}, "pkgs": [], "title": "ADAS-7: RC → AW"}

    def _src(self, key="ADAS-7") -> str:
        """Ветка под MR в накат на remote (сами в ветку наката не пушим)."""
        return f"orc/ride-2026.48.2-{key}"

    def _ride_untouched(self):
        self.assertEqual(_git(self.wt, "rev-parse", "HEAD"), _git(self.wt, "rev-parse", "origin/test/2026.48.2"))
        self.assertEqual(_git(self.origin, "rev-parse", "test/2026.48.2"), _git(self.wt, "rev-parse", "HEAD"))

    def _ride(self, **kw):
        _git(self.origin, "update-ref", "refs/merge-requests/3000/head", "orc/rc")  # MR мог получить новый коммит
        return RP.ride_work(self._ctx(), "test/2026.48.2", self.WORK, "ADAS-7", **kw)

    def test_ride_after_build_and_foreign_check(self):
        with (
            mock.patch("orchestrator.core.services.vcs.repo.build_ok", return_value=True) as build,
            mock.patch("orchestrator.agents.shared.land.push", return_value=True) as push,
        ):
            r = self._ride()
        self.assertTrue(r.get("ok"), r)
        self.assertEqual(r["nodes"], ["rc_node"])
        build.assert_called_once()
        push.assert_not_called()  # в ветку наката сами не пушим
        self._ride_untouched()
        src = self._src()
        self.assertEqual(r["source"], src)
        self.assertNotIn("Handle_FT_DBC_VehicleData", _git(self.origin, "show", f"{src}:{A.MAIN}"))
        self.assertEqual(_git(self.origin, "rev-list", "--count", f"test/2026.48.2..{src}").strip(), "1")  # один коммит
        self.assertTrue(
            _git(self.origin, "log", "-1", "--format=%s", src).startswith("ADAS-7: RC → AW (adcu_soc_sw!3000)")
        )

    def test_red_build_not_pushed(self):
        with (
            mock.patch("orchestrator.core.services.vcs.repo.build_ok", return_value=False),
            mock.patch("orchestrator.agents.shared.land.push") as push,
        ):
            r = self._ride()
        self.assertIn("сборка или тесты adcu", r["refused"])
        push.assert_not_called()
        self.assertEqual(_git(self.wt, "rev-parse", "HEAD"), _git(self.wt, "rev-parse", "origin/test/2026.48.2"))

    def test_code_conflict_refused(self):
        # в ветке наката ту же строку уже поправили иначе — конфликт в коде: не катаю, ветка как была
        with open(os.path.join(self.wt, A.MAIN)) as f:
            t = f.read()
        with open(os.path.join(self.wt, A.MAIN), "w") as f:
            f.write(t.replace("rc_node->Handle_FT_DBC_VehicleData(data);", "rc_node->Other(data);"))
        _git(self.wt, "commit", "-qam", "чужая правка в накате")
        head = _git(self.wt, "rev-parse", "HEAD")
        with mock.patch("orchestrator.agents.shared.land.push") as push:
            r = self._ride()
        self.assertIn("конфликт", r["refused"])
        push.assert_not_called()
        self.assertEqual(_git(self.wt, "rev-parse", "HEAD"), head)

    def _day_change(self, main_from: str, main_to: str = "", cf: str = ""):
        """Чужая правка дня в ветке наката (не в master)."""
        with open(os.path.join(self.wt, A.MAIN)) as f:
            t = f.read()
        with open(os.path.join(self.wt, A.MAIN), "w") as f:
            f.write(t.replace(main_from, main_to) if main_to else t)
        if cf:
            with open(os.path.join(self.wt, RP.CONANFILE), "w") as f:
                f.write(cf)
        _git(self.wt, "commit", "-qam", "чужая правка дня")
        return _git(self.wt, "rev-parse", "HEAD")

    def test_conflict_resolved_only_in_ride(self):
        self._day_change("rc_node->Handle_FT_DBC_VehicleData(data);", "rc_node->Other(data);")
        seen = []

        def resolve(path, files):  # «модель»: убирает маркеры, оставляя чужую строку
            seen.append(files)
            f = os.path.join(path, A.MAIN)
            text = open(f).read()
            # совмещает: чужая строка дня остаётся, своя правка — рядом
            text = re.sub(
                r"<<<<<<< [^\n]*\n(.*?)=======\n.*?>>>>>>> [^\n]*\n", r"\1// rc: подписка\n", text, flags=re.S
            )
            open(f, "w").write(text)

        with (
            mock.patch("orchestrator.core.services.vcs.repo.build_ok", return_value=True),
            mock.patch("orchestrator.agents.shared.land.push", return_value=True) as push,
        ):
            r = self._ride(resolve=resolve)
        self.assertTrue(r.get("ok"), r)
        self.assertEqual(seen, [[A.MAIN]])
        self.assertEqual(r["resolved"], [A.MAIN])
        push.assert_not_called()
        merged = _git(self.origin, "show", f"{self._src()}:{A.MAIN}")
        self.assertIn("rc_node->Other(data);", merged)  # чужое на месте
        self.assertIn("// rc: подписка", merged)  # своё тоже
        self.assertIn("rc_node->Handle_FT_DBC_VehicleData", _git(self.origin, "show", f"master:{A.MAIN}"))

    def test_conflict_markers_left_or_scope_refused(self):
        head = self._day_change("rc_node->Handle_FT_DBC_VehicleData(data);", "rc_node->Other(data);")
        with mock.patch("orchestrator.agents.shared.land.push") as push:
            r = self._ride(resolve=lambda path, files: None)
            self.assertIn("маркеры остались", r["refused"])

            def wide(path, files):  # разрешил, но заодно полез в чужой файл
                f = os.path.join(path, A.MAIN)
                open(f, "w").write(re.sub(r"<{7}.*?>{7}[^\n]*\n", "", open(f).read(), flags=re.S))
                open(os.path.join(path, "other.txt"), "w").write("x")

            r = self._ride(resolve=wide)
            self.assertIn("вышла за файлы MR", r["refused"])
        push.assert_not_called()
        self.assertEqual(_git(self.wt, "rev-parse", "HEAD"), head)

    def test_pin_conflict_not_for_model(self):
        _git(self.origin, "checkout", "-q", "orc/rc")
        with open(os.path.join(self.origin, RP.CONANFILE), "w") as f:
            f.write('self.requires("nav/3@atom/mr-1")\n')
        _git(self.origin, "commit", "-qam", "пин nav")
        _git(self.origin, "checkout", "-q", "master")
        self._day_change("", cf='self.requires("nav/2@atom/mr-9")\n')
        called = []
        r = self._ride(resolve=lambda p, f: called.append(f))
        self.assertIn("конфликт пинов", r["refused"])
        self.assertEqual(called, [])

    def test_submodule_work_bumps_gitlink(self):
        """03.12 atom_addon!346: работа из MR сабмодуля — ссылка depend/atom_addon на голову MR, сборка с ней, один
        коммит; ветка наката не тронута."""
        sub = os.path.join(self.wt, "depend", "atom_addon")
        seen = {}

        def set_submodule(wt, path, project, branch, sha):
            seen.update(path=path, project=project, branch=branch, sha=sha)
            os.makedirs(sub, exist_ok=True)
            _git(sub, "init", "-q", "-b", "master")
            with open(os.path.join(sub, "config.atom_app.cfg"), "w") as f:
                f.write('da_thread_parameters = "threads=1"\n')
            _git(sub, "add", "-A")
            _git(sub, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "пулы DA")
            _git(wt.path, "add", "--", path)
            return True

        ctx = self._ctx()
        ctx.services.git.set_submodule = set_submodule
        mr = {
            "id": "adas/mw/adcu/ft_project_atom_addon!346",
            "iid": 346,
            "project": "adas/mw/adcu/ft_project_atom_addon",
        }
        work = {"adcu": None, "pkgs": [], "subs": [{"mr": mr, "path": "depend/atom_addon"}], "title": "ADAS-9: пулы DA"}
        with (
            mock.patch("orchestrator.core.services.vcs.repo.build_ok", return_value=True) as build,
            mock.patch("orchestrator.agents.shared.land.push", return_value=True),
        ):
            r = RP.ride_work(ctx, "test/2026.48.2", work, "ADAS-9")
        self.assertTrue(r.get("ok"), r)
        build.assert_called_once()
        self.assertEqual(
            (seen["path"], seen["branch"], seen["sha"]),
            ("depend/atom_addon", "refs/merge-requests/346/head", "FETCH_HEAD"),
        )
        tree = _git(self.origin, "ls-tree", self._src("ADAS-9"), "--", "depend/atom_addon").split()
        self.assertEqual(tree[:3], ["160000", "commit", _git(sub, "rev-parse", "HEAD").strip()])
        self.assertEqual(
            _git(self.origin, "log", "-1", "--format=%s", self._src("ADAS-9")).strip(),
            "ADAS-9: пулы DA (ft_project_atom_addon!346)",
        )
        self._ride_untouched()

    def test_package_only_work_pins(self):
        # работа только из MR пакетов (LMB + adas-spec): пины в conanfile ветки наката, lock по её графу, один коммит
        def pins(path, refs):
            with open(os.path.join(path, RP.CONANFILE), "w") as f:
                f.write('self.requires("nav/9@atom/mr-182")\n')
            return {"done": ["nav/1@atom/stable → nav/9@atom/mr-182"]}

        work = {
            "adcu": None,
            "pkgs": [{"mr": {"id": "g/nav!182"}, "refs": ["nav/9@atom/mr-182"]}],
            "title": "ADAS-8: lmb",
        }
        with (
            mock.patch.object(RP, "apply_pins", side_effect=pins),
            mock.patch.object(RP, "check_graph", return_value=(True, "")) as graph,
            mock.patch("orchestrator.core.services.vcs.repo.build_ok", return_value=True),
            mock.patch("orchestrator.agents.shared.land.push", return_value=True),
        ):
            r = RP.ride_work(self._ctx(), "test/2026.48.2", work, "ADAS-8")
        self.assertTrue(r.get("ok"), r)
        self.assertEqual(r["pins"], ["nav: 1@atom/stable → 9@atom/mr-182"])
        graph.assert_called_once()  # lock — по графу ветки наката
        self.assertEqual(
            _git(self.origin, "log", "-1", "--format=%s", self._src("ADAS-8")).strip(), "ADAS-8: lmb (nav!182)"
        )
        self._ride_untouched()

    def test_day_pin_of_someone_else_not_overwritten(self):
        # Иван поставил в ветку наката свой nav — наша работа с пином nav не перетирает его, а отказывает
        self._day_change("", cf='self.requires("nav/7@atom/temp")\n')
        work = {
            "adcu": None,
            "pkgs": [{"mr": {"id": "g/nav!418"}, "refs": ["nav/9@atom/mr-418"]}],
            "title": "ADAS-8: x",
        }
        with mock.patch.object(RP, "apply_pins") as pins, mock.patch("orchestrator.agents.shared.land.push") as push:
            _git(self.wt, "update-ref", "refs/remotes/origin/master", _git(self.origin, "rev-parse", "master").strip())
            r = RP.ride_work(self._ctx(), "test/2026.48.2", work, "ADAS-8")
        self.assertIn("уже поставлен другим", r["refused"])
        self.assertIn("nav/7@atom/temp", r["refused"])
        pins.assert_not_called()
        push.assert_not_called()

    def test_combined_build_supersedes_that_day_pin_only(self):
        self._day_change("", cf='self.requires("nav/7@atom/temp")\n')
        _git(self.wt, "update-ref", "refs/remotes/origin/master", _git(self.origin, "rev-parse", "master").strip())
        work = {"adcu": None, "pkgs": [{"mr": {"id": "g/nav!418"}, "refs": ["nav/8@atom/temp"]}], "title": "ADAS-8: x"}

        def pins(path, refs):
            with open(os.path.join(path, RP.CONANFILE), "w") as f:
                f.write('self.requires("nav/8@atom/temp")\n')
            return {"done": ["nav/7@atom/temp → nav/8@atom/temp"]}

        with (
            mock.patch.object(RP, "apply_pins", side_effect=pins),
            mock.patch.object(RP, "check_graph", return_value=(True, "")),
            mock.patch("orchestrator.core.services.vcs.repo.build_ok", return_value=True),
            mock.patch("orchestrator.agents.shared.land.push", return_value=True),
        ):
            other = RP.ride_work(self._ctx(), "test/2026.48.2", work, "ADAS-8", supersede={"nav": "nav/6@atom/temp"})
            self.assertIn("уже поставлен другим", other["refused"])  # совмещали с другим пином — нельзя
            r = RP.ride_work(self._ctx(), "test/2026.48.2", work, "ADAS-8", supersede={"nav": "nav/7@atom/temp"})
        self.assertTrue(r.get("ok"), r)
        self.assertEqual(r["combined"], {"nav": "nav/7@atom/temp"})

    def test_already_in_ride(self):
        with (
            mock.patch("orchestrator.core.services.vcs.repo.build_ok", return_value=True),
            mock.patch("orchestrator.agents.shared.land.push", return_value=True),
        ):
            self._ride()
            r = self._ride()
        self.assertTrue(r.get("ok"), r)  # повтор — та же ветка под MR перезаписывается, ветка наката не тронута
        self._ride_untouched()
        self.assertEqual(_git(self.origin, "rev-list", "--count", f"test/2026.48.2..{self._src()}").strip(), "1")


POST = "🤖 **Сборка на накат (2026.48.2)**\n**Ветка:** https://gl/adcu/-/tree/test/2026.48.2\nзалить в ветку до **16:30 МСК**."


class TestRideBot(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        self.reports = []
        now = time.time()
        self.mm = SimpleNamespace(
            channel_posts=lambda ch, since_s: [
                {"post_id": "p1", "root_id": "p1", "author": "cp_adasbot-bot", "at": now - 60, "text": POST},
                {"post_id": "p2", "root_id": "p1", "author": "x", "at": now, "text": "Сборка на накат (2026.48.2)"},
            ]
        )

    def ctx(self, settings=None):
        c = Context(
            Settings(settings or {}),
            SimpleNamespace(mattermost=self.mm, gitlab=stub_gitlab()),
            self.led,
            Logger(quiet=True),
            dry_run=False,
            run_id="r",
        )
        c.report = lambda target, text, once="": self.reports.append(text)
        return c

    def test_flagged_waiting_work_blocks_rival(self):
        # 18.11: ADAS-52713 (LMB !182) помечена и ждёт navigation!418; ADAS-52774 (LMB !150) — тот же пакет: не катить
        from orchestrator.agents.ride import ride_works as RW

        lmb = lambda iid: {"mr": {"id": f"g/lmb!{iid}"}, "refs": [f"local_map_builder/0.4.14-{iid}@atom/mr-{iid}"]}
        all_ws = {
            "ADAS-1": {"adcu": None, "pkgs": [lmb(182)], "title": "a", "blocked": "navigation!418: не опубликован"},
            "ADAS-2": {"adcu": None, "pkgs": [lmb(150)], "title": "b"},
        }
        ctx = self.ctx()
        RB.want(ctx, "ADAS-1", {"id": "g/lmb!182"}, "a", owner=True)
        with (
            mock.patch.object(RB, "minutes_left", return_value=120),
            mock.patch.object(RB, "master_conanfile", return_value=""),
            mock.patch.object(
                RW,
                "works",
                side_effect=lambda c, cf, include_blocked=False: {
                    k: w for k, w in all_ws.items() if include_blocked or not w.get("blocked")
                },
            ),
        ):
            out = RB.one(ctx, RB.latest_post(ctx))
        self.assertEqual(out["queued"], [])  # ни ждущая, ни её соперник
        self.assertEqual(self.led.work_items("queued"), [])
        self.assertFalse([r for r in self.reports if "какую катать" in r])  # выбор уже сделан пометкой

    def test_merge_opens_mr_with_short_note(self):
        # 18.11: в ветку наката сами не пушим — MR в неё; описание и тред бота: что меняется, конфликты, совмещено
        created = []
        gl = stub_gitlab(
            host=lambda: "https://gl",
            create_mr=lambda project, src, target, title, desc: created.append((src, target, title, desc))
            or f"{project}!77",
        )
        ctx = self.ctx()
        ctx.services.gitlab = gl
        replies = []
        self.mm.reply = lambda ch, text, root_id=None: replies.append(text)
        post = {**RB.parse(POST), "post_id": "p1", "channel_id": "c", "ts": time.time()}
        res = {
            "ok": True,
            "source": "orc/ride-2026.48.2-ADAS-1",
            "sha": "abc123456",
            "nodes": ["rc_node"],
            "pins": ["navigation: 0.16.0@atom/stable → 0.16.0-194-gf00ba7f@atom/temp"],
            "resolved": ["a.cpp"],
            "mrs": ["adcu_soc_sw!3000", "navigation!418"],
            "combined": {"navigation": "navigation/0.16.0-193-g4495d66@atom/temp"},
        }
        with (
            mock.patch.object(RB, "minutes_left", return_value=120),
            mock.patch("orchestrator.agents.ride.ride_pin.ride_work", return_value=dict(res)),
        ):
            r = RB.run_merge(ctx, {"post": post, "key": "ADAS-1", "mr": {"id": "x!1"}, "desc": "RC → AW", "work": {}})
        self.assertEqual(r["mr"], "adas/mw/adcu/adcu_soc_sw!77")
        src, target, title, desc = created[0]
        self.assertEqual((src, target), ("orc/ride-2026.48.2-ADAS-1", "test/2026.48.2"))
        self.assertIn("накат 2026.48.2", title)
        for part in (
            "Что меняется: ноды rc_node",
            "Конфликты: с правками дня в a.cpp",
            "Совмещено в один пакет: navigation",
        ):
            self.assertIn(part, desc)
        self.assertIn("https://gl/adas/mw/adcu/adcu_soc_sw/-/merge_requests/77", replies[0])  # тред бота — со ссылкой

    def test_parse_and_deadline(self):
        self.assertEqual(RB.parse(POST), {"version": "2026.48.2", "branch": "test/2026.48.2", "deadline": "16:30"})
        self.assertIsNone(RB.parse("просто текст"))
        msk = __import__("datetime").timezone(__import__("datetime").timedelta(hours=3))
        ts = __import__("datetime").datetime(2026, 11, 24, 13, 0, tzinfo=msk).timestamp()
        self.assertEqual(
            RB.minutes_left(ts, "16:30", now=__import__("datetime").datetime(2026, 11, 24, 16, 0, tzinfo=msk)), 30
        )

    def test_owner_request_queued_auto_mark_notified(self):
        ctx = self.ctx()
        RB.want(ctx, "ADAS-1", {"id": "p!1", "branch": "b"}, "RC → AW", owner=True)
        RB.want(ctx, "ADAS-2", {"id": "p!2", "branch": "c"}, "BlackBox → AW", owner=False)
        with mock.patch.object(RB, "minutes_left", return_value=120):
            out = RB.one(ctx, RB.latest_post(ctx))
        self.assertEqual(sorted(out["queued"]), ["ADAS-1", "ADAS-2"])  # ride_merge(я)=auto, ride_auto=notify
        self.assertEqual([w["kind"] for w in self.led.work_items("queued")], [RB.RIDE_KIND] * 2)
        self.assertIn("проверяю и докидываю", self.reports[-1])
        with mock.patch.object(RB, "minutes_left", return_value=120):
            self.assertEqual(len(RB.poll(ctx, None)), 1)  # пост смотрится каждый тик до дедлайна
            RB.one(ctx, RB.latest_post(ctx))
        self.assertEqual(len(self.led.work_items("queued")), 2)  # но задания наката не дублируются
        with mock.patch.object(RB, "minutes_left", return_value=0):
            self.assertEqual(RB.poll(ctx, None), [])  # дедлайн прошёл

    def test_late_and_ask(self):
        ctx = self.ctx({"autonomy": {"ride_auto": {"other": "ask"}}})
        RB.want(ctx, "ADAS-2", {"id": "p!2", "branch": "c"}, "", owner=False)
        with mock.patch.object(RB, "minutes_left", return_value=120):
            out = RB.one(ctx, RB.latest_post(ctx))
        self.assertEqual((out["queued"], out["asked"]), ([], ["ADAS-2"]))
        self.assertIn("«@qwen закинь ADAS-2 в накат»", self.reports[-1])
        self.led.mark("ride_bot", "x")
        with mock.patch.object(RB, "minutes_left", return_value=5):
            out = RB.one(self.ctx(), {**RB.latest_post(ctx), "post_id": "p9"})
        self.assertEqual(out["queued"], [])
        self.assertIn("не успеть", self.reports[-1])


class TestChecklist(unittest.TestCase):
    P = {
        "var": "rc_node",
        "topics": ["/assist/rc/state", "/assist/rc/cmd"],
        "inputs": [{"frame": "FT_DBC_VehicleData"}],
    }

    def test_build_render_and_bag(self):
        cfg = {
            "adas_full.json": ["vehicle/#/assist/rc/state"],
            "rc.json": ["vehicle/#/assist/rc/state"],
            "sea.json": ["x/y"],
        }
        cl = RC.build(self.P, cfg)
        self.assertEqual((cl["class"], cl["trip_manager"]), ("can", ["rc.json"]))
        self.assertEqual([r["configs"] for r in cl["record"]], [["adas_full.json", "rc.json"], []])
        text = RC.render(cl)
        self.assertIn("`/assist/rc/cmd` ❗ нет в рекордере", text)
        bag = [
            {"topic": "/vehicle/VIN/assist/rc/state", "files": 120},
            {"topic": "/engineering/NodeHealth", "files": 5},
        ]
        res = RC.check_bag(bag, cl)
        self.assertFalse(res["ok"])
        self.assertEqual([x["topic"] for x in res["missing"]], ["/assist/rc/cmd"])
        self.assertEqual(res["telemetry_missing"], ["PerfStats", "LinuxStats"])
        self.assertEqual(RC.node_class({"var": "pmb_node", "inputs": []}), "parking")
        self.assertEqual(RC.node_class({"var": "fcw_node", "inputs": []}), "adas")


class TestGateItem(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        gl = stub_gitlab(
            mrs_for_ticket=lambda key, repo=None: [{"id": "adas/mw/adcu/adcu_soc_sw!3000", "mine": True, "title": "RC"}]
        )
        self.ctx = Context(
            Settings({}),
            SimpleNamespace(gitlab=gl, jira=SimpleNamespace(), mattermost=SimpleNamespace()),
            self.led,
            Logger(quiet=True),
            dry_run=False,
            run_id="r",
        )
        self.ctx.report = lambda *a, **k: None

    def _check(self, pas, con, head="c0ffee"):
        src = SimpleNamespace(ref="refs/x", _git=lambda *a: head)
        with (
            mock.patch.object(A, "fetch", return_value=src),
            mock.patch.object(A, "passport", return_value=pas),
            mock.patch.object(A, "contract", return_value=con),
            mock.patch.object(RC, "recorder_configs", return_value={}),
        ):
            OI1.check(self.ctx, {"unit": "ADAS-7"})

    def _items(self, **ok):
        ids = ["contract", "criterion", "layout", "aw_param", "drift"]
        rec = {
            "contract": "contract",
            "criterion": "impl",
            "layout": "layout",
            "aw_param": "impl",
            "drift": "contract_fix",
        }
        return [
            {"id": i, "ok": ok.get(i, False), "detail": "t.cpp" if i == "contract" else "x", "recipe": rec[i]}
            for i in ids
        ]

    def _run(self, items):
        pas = {
            "var": "rc_node",
            "class": "rc::RCNode",
            "calls": [],
            "registered": True,
            "inherits_aw": True,
            "bridges": [],
            "topics": [],
            "inputs": [],
            "key": "rc",
            "default": True,
            "line": 9,
            "ref": "abc",
            "dir": "app/atom/rc",
            "files": [],
            "lines_of_code": 1,
            "threads": 0,
            "tests": [],
        }
        src = SimpleNamespace(ref="refs/x", _git=lambda *a: "c0ffee")
        with (
            mock.patch.object(A, "fetch", return_value=src),
            mock.patch.object(A, "passport", return_value=pas),
            mock.patch.object(A, "formula_gate", return_value=items),
            mock.patch.object(RC, "recorder_configs", return_value={}),
        ):
            OI1.check(self.ctx, {"unit": "ADAS-7"})

    def _queued(self):
        return [w for w in self.led.work_items("queued") if w["kind"] == "task.resume"]

    def test_formula_first_red_recipe_busy_tries_green(self):
        OI.add(self.ctx, "ADAS-7", "aw_formula", "rc_node", "формула", owner=OI.DAEMON)
        self.assertEqual(len(CL.aw_blockers(self.ctx, "ADAS-7")), 1)
        self._run(self._items(contract=True))  # контракт есть → следующий красный — критерий → рецепт impl
        q = self._queued()
        self.assertEqual(len(q), 1)
        self.assertIn("СТУПЕНЬ 2", q[0]["payload"])
        self.assertEqual(units.get(self.led, "ADAS-7", "aw")["contract_sha"], "c0ffee")
        self._run(self._items(contract=True))  # задание ещё в очереди — над задачей работают, не дублируем
        self.assertEqual(len(self._queued()), 1)
        self.led.work_finish(q[0]["id"], "done")
        self._run(self._items(contract=True, criterion=True, aw_param=True, drift=True))  # раскладка → рецепт layout
        q2 = self._queued()
        self.assertIn("app/atom", q2[0]["payload"])
        for w in q2:
            self.led.work_finish(w["id"], "done")
        self._run(self._items(contract=True, criterion=True, aw_param=True, drift=True))
        for w in self._queued():
            self.led.work_finish(w["id"], "done")
        self._run(self._items(contract=True, criterion=True, aw_param=True, drift=True))  # 3-я попытка — тебе
        self.assertEqual(self._queued(), [])
        self._run(self._items(contract=True, criterion=True, layout=True, aw_param=True, drift=True))  # всё зелёное
        self.assertEqual({p["kind"] for p in OI.open_list(self.led, "ADAS-7")}, {"ride_check"})
        self.assertIn("bags.gate", [w["kind"] for w in self.led.work_items("queued")])
        self.assertIn("Чек-лист заезда — rc_node", units.get(self.led, "ADAS-7", "ride_checklist")["text"])

    def test_infra_failure_not_counted(self):
        OI.add(self.ctx, "ADAS-7", "aw_formula", "rc_node", "формула", owner=OI.DAEMON)
        self._run(self._items(contract=True))  # → рецепт impl, попытка 1
        for w in self._queued():
            self.led.work_finish(w["id"], "done")
        units.put(self.led, "ADAS-7", "infra", {"why": "lock не перегенерировался", "at": time.time() + 1})
        self._run(self._items(contract=True))  # сбой инфраструктуры свежий — ждём починки, не тратим попытку
        self.assertEqual(self._queued(), [])
        at = time.time() - OIA.INFRA_HOLD_S - 1
        units.put(self.led, "ADAS-7", "infra", {"why": "lock", "at": at})
        card = units.get(self.led, "ADAS-7", "aw")
        units.put(self.led, "ADAS-7", "aw", {**card, "queued_at": at - 10})
        self._run(self._items(contract=True))  # пауза вышла — повтор без счёта
        self.assertEqual(len(self._queued()), 1)
        self.assertEqual(units.get(self.led, "ADAS-7", "aw")["tries"]["criterion"], 1)

    def test_clean_rides_then_legacy_removed(self):
        # один заезд — не показатель: после N чистых заездов (и не раньше срока) — рецепт удаления легаси
        self.ctx.settings = Settings({"aw": {"clean_rides": 2, "legacy_days": 0}})
        OI.add(self.ctx, "ADAS-7", "ride_check", "rc_node", "заезд", owner=OI.ME)
        state = {"legacy": {"var": "rc_node"}}
        src = SimpleNamespace()
        with (
            mock.patch.object(A, "fetch", return_value=src),
            mock.patch.object(A, "switch_gate", side_effect=lambda s, v: {"legacy": state["legacy"], "base": "rc"}),
        ):
            units.put(self.led, "ADAS-7", "ride_result", {"ok": True, "bag": "BAG_1"})
            OI1.check(self.ctx, {"unit": "ADAS-7"})  # 1/2 — следующий заезд
            kinds = [p["kind"] for p in OI.open_list(self.led, "ADAS-7")]
            self.assertEqual(kinds, ["ride_check"])
            units.put(self.led, "ADAS-7", "ride_result", {"ok": True, "bag": "BAG_2"})
            OI1.check(self.ctx, {"unit": "ADAS-7"})  # 2/2 → удалить легаси
            OI1.check(self.ctx, {"unit": "ADAS-7"})
            q = self._queued()
            self.assertEqual(len(q), 1)
            self.assertIn("легаси больше не нужен", q[0]["payload"])
            self.assertIn("BAG_1", q[0]["payload"])
            self.led.work_finish(q[0]["id"], "done")
            state["legacy"] = None
            OI1.check(self.ctx, {"unit": "ADAS-7"})
        self.assertEqual(OI.open_list(self.led, "ADAS-7"), [])

    def test_formula_gate_orders_contract_first(self):
        p = {
            "var": "rc_node",
            "class": "rc::RCNode",
            "calls": [],
            "registered": True,
            "inherits_aw": True,
            "bridges": [],
            "dir": "app/common/x",
            "files": ["a.cpp"],
        }
        src = SimpleNamespace(files=lambda path: [], show=lambda f: "", _git=lambda *a: "")
        with mock.patch.object(A, "contract", return_value={"tests": [], "legacy": False, "aw": False, "drift": []}):
            items = A.formula_gate(src, p, {})
        self.assertEqual(A.first_red(items)["recipe"], "contract")  # теста паритета нет — сначала он, на легаси
        self.assertFalse([i for i in items if i["id"] == "layout"][0]["ok"])  # не в app/atom

    def test_bus_entry_and_test_split(self):
        # ADAS-54976: полный цикл кормил ноду POD-кадром мимо адаптера и повторял сценарии node_test пакета
        texts = {
            "tests/adapter/rc_full_cycle_test.cpp": "#include <atom/messages/pod/vehicle/atom/can/bd.pod.h>\n"
            "TEST_P(RcFullCycleFixture, IviOffReturnsFromPrepareToOff)\nTEST_P(RcFullCycleFixture, KeepsOff)\n",
            "app/atom/rc/tests/node_test.cpp": "TEST_F(RcNodeTest, IviOffReturnsFromPrepareToOff)\nTEST_F(RcNodeTest, Edge)\n",
            "tests/CMakeLists.txt": "add_executable(rc_node_test_exe ${PROJECT_SOURCE_DIR}/app/atom/rc/tests/node_test.cpp)",
        }
        src = SimpleNamespace(
            show=lambda f: texts.get(f, ""),
            files=lambda path: [f for f in texts if f.startswith(path + "/")],
        )
        tests = ["tests/adapter/rc_full_cycle_test.cpp"]
        self.assertTrue(A.bus_entry(src, tests))
        split = A.test_split(src, "app/atom/rc", tests)
        self.assertIn("IviOffReturnsFromPrepareToOff", split[0])
        self.assertNotIn("Edge", split[0])
        self.assertEqual(len(split), 1)  # тест пакета в ctest adcu — не нарушение: у пакета в adcu своего CI нет
        texts["tests/adapter/rc_full_cycle_test.cpp"] = (
            texts["tests/adapter/rc_full_cycle_test.cpp"]
            .replace("#include <atom/messages", '#include "simulated_vehicle.hpp"\n#include <atom/messages')
            .replace("IviOffReturnsFromPrepareToOff", "IviOffViaCan")
        )
        texts["tests/CMakeLists.txt"] = ""
        self.assertEqual(A.bus_entry(src, tests), [])  # через SimulatedVehicle — полный цикл
        self.assertEqual(A.test_split(src, "app/atom/rc", tests), [])
        self.assertEqual(A.test_split(src, "app/common/x", tests), [])  # нода ещё не пакетом

    def test_include_not_drift(self):
        diff = '-#include "rc_node.h"\n+#include "atom/rc/node.h"\n+    EXPECT_TRUE(x);\n'
        src = SimpleNamespace(_git=lambda *a: diff, ref="r")
        self.assertEqual(A.test_drift(src, "t.cpp", "base"), ["EXPECT_TRUE(x);"])  # include — не дрейф

    def test_switch_gate_like_da(self):
        # легаси не тронут за "rc_legacy"=false, AW рядом за "rc"=true и не строится при легаси
        main = """
void atomApptoCAN_node::makeNodes() {
    makeNodeFromConfigOrDefault(confDoc, "rc_legacy", false, [this] () {
        this->rc_node = std::make_unique<rc::RCNode>();
    });
    makeNodeFromConfigOrDefault(confDoc, "rc", true, [this] () -> bool {
        if (this->rc_node != nullptr) { return false; }
        this->rc_aw_node = std::make_unique<atom::rc::AWNode>(ctx, cfg);
        this->aw_manager->AddNode(this->rc_aw_node.get());
        return true;
    });
}
void atomApptoCAN_node::Start() { if (rc_node) { rc_node->Start(); } }
"""
        files = {A.MAIN: main}
        src = SimpleNamespace(show=lambda f: files.get(f, ""))
        aw_pass = {
            "var": "rc_aw_node",
            "class": "atom::rc::AWNode",
            "registered": True,
            "inherits_aw": True,
            "calls": [],
            "bridges": [],
            "dir": "app/atom/rc/include/atom/rc",
            "files": ["x"],
        }
        with mock.patch.object(A, "passport", return_value=aw_pass):
            sw = A.switch_gate(src, "rc_node")
            self.assertTrue(sw["ok"], sw["items"])
            self.assertEqual((sw["legacy"]["var"], sw["base"]), ("rc_node", "rc"))
            files[A.MAIN] = main.replace("if (this->rc_node != nullptr) { return false; }", "")
            sw = A.switch_gate(src, "rc_node")
            self.assertFalse(sw["ok"])  # обе ноды могут работать одновременно
            self.assertIn("взаимоисключение", [w for w, ok, d in sw["items"] if not ok][0])
            files[A.MAIN] = main.replace('"rc_legacy", false', '"rc_legacy", true')
            self.assertFalse(A.switch_gate(src, "rc_node")["ok"])  # по умолчанию должен быть AW

    def test_contract_params(self):
        t = "INSTANTIATE_TEST_SUITE_P(Rc, RcFixture, ::testing::Values(GraphKind::Bridge));"
        self.assertEqual(A.contract_params(t), {"instantiated": True, "legacy": True, "aw": False})
        t2 = t.replace("GraphKind::Bridge)", "GraphKind::Bridge, GraphKind::AwNodes)")
        self.assertTrue(A.contract_params(t2)["aw"])


class TestBagGate(unittest.TestCase):
    def test_pick_and_evaluate(self):
        from orchestrator.agents.ride import bag_gate as BG

        rows = [
            {
                "bag_name": "B1",
                "duration": 300,
                "to_unpack_status": "Done",
                "record_date": "2026-11-16T10:00",
                "ai_tags": {"overall": {"parking": 100}},
            },
            {"bag_name": "B2", "duration": 60, "to_unpack_status": "Done", "record_date": "2026-11-17T10:00"},
            {"bag_name": "B3", "duration": 600, "to_unpack_status": "Done", "record_date": "2026-11-17T09:00"},
            {"bag_name": "B4", "duration": 600, "to_unpack_status": "None", "record_date": "2026-11-17T11:00"},
        ]
        self.assertEqual([r["bag_name"] for r in BG.pick(rows, "can")], ["B3", "B1"])  # коротких и нераспакованных нет
        self.assertEqual([r["bag_name"] for r in BG.pick(rows, "parking")], ["B1"])  # парковке — с тегом
        per = [{"bag": "B3", "vehicle": "pt", "date": "2026-11-17", "outputs_present": 2, "outputs_total": 2}]
        res = BG.evaluate(per, "rc_node")
        self.assertEqual((res["baseline"], res["ready"]), (True, False))
        self.assertIn("ноды нет в replay — подключить", res["offline"])
        self.assertIn("replay_ab на B3: запись против live=tsr", BG.evaluate(per, "tsr_node", "tsr")["offline"])
        with mock.patch.object(BG, "HARNESS", {"rc_node"}):
            self.assertTrue(BG.evaluate(per, "rc_node", "rc")["ready"])
        flags = ["lmb", "localization", "parking", "tsr"]
        self.assertEqual(
            (BG.replay_flag("parking_node", "aps", flags), BG.replay_flag("rc_node", "rc", flags)), ("parking", "")
        )
        self.assertIn("выходы ноды 2/2", BG.render("ADAS-7", "rc_node", res))


TO = {"mm": {"post_id": "p"}}


class TestMigrateEpic(unittest.TestCase):
    def test_epic_becomes_task_under_it(self):
        from orchestrator.agents.chat import aw as AW

        led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        jira = SimpleNamespace(
            search=lambda jql, limit=1: (
                [{"key": "ADAS-52366", "type": "Epic"}] if "52366" in jql else [{"key": "ADAS-9", "type": "Task"}]
            )
        )
        ctx = Context(
            Settings({}),
            SimpleNamespace(jira=jira, gitlab=stub_gitlab()),
            led,
            Logger(quiet=True),
            dry_run=False,
            run_id="r",
        )
        OI.add(ctx, "ADAS-52366", "aw_gate", "rc_node", "старый гейт", owner=OI.DAEMON)
        sent, queued = [], []
        pas = {
            "var": "rc_node",
            "class": "rc::RCNode",
            "key": "rc",
            "calls": [],
            "default": True,
            "line": 1,
            "ref": "a",
            "dir": "d",
            "files": [],
            "lines_of_code": 1,
            "threads": 0,
            "tests": [],
            "inputs": [],
            "topics": [],
            "registered": False,
            "inherits_aw": False,
            "bridges": [],
        }
        with (
            mock.patch.object(
                AW, "take_task", return_value={"aw_tasks": ["rc_node: [ADAS-9](u) под ADAS-52366"]}
            ) as tt,
            mock.patch.object(A, "fetch", return_value=SimpleNamespace(ref="r", _git=lambda *a: "c0ffee")),
            mock.patch.object(A, "passport", return_value=pas),
            mock.patch.object(AW.status, "say", lambda c, to, t: sent.append(t)),
            mock.patch.object(ACT, "queue_task", lambda c, to, k, req: queued.append((k, req))),
        ):
            r = AW.take_migrate(ctx, Call(arg="ADAS-52366 rc", to=TO))
        tt.assert_called_once()
        self.assertEqual(r["aw_migrate"], "ADAS-9")
        self.assertEqual(queued[0][0], "ADAS-9")
        self.assertIn("СТУПЕНЬ 1", queued[0][1])
        self.assertEqual(units.get(led, "ADAS-9", "aw")["package"], "app/atom/rc")
        self.assertEqual([p["kind"] for p in OI.open_list(led, "ADAS-52366")], [])  # старый гейт эпика закрыт
        self.assertEqual([p["kind"] for p in OI.open_list(led, "ADAS-9")], ["aw_formula"])

    def test_no_key_creates_task_then_stage1(self):
        from orchestrator.agents.chat import aw as AW

        led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        jira = SimpleNamespace(
            search=lambda jql, limit=1: [{"key": "ADAS-9", "type": "Task", "status_category": "new"}]
        )
        ctx = Context(
            Settings({}),
            SimpleNamespace(jira=jira, gitlab=stub_gitlab()),
            led,
            Logger(quiet=True),
            dry_run=False,
            run_id="r",
        )
        pas = {
            "var": "rc_node",
            "class": "rc::RCNode",
            "key": "rc",
            "calls": [],
            "default": True,
            "line": 1,
            "ref": "a",
            "dir": "d",
            "files": [],
            "lines_of_code": 1,
            "threads": 0,
            "tests": [],
            "inputs": [],
            "topics": [],
            "registered": False,
            "inherits_aw": False,
            "bridges": [],
        }
        queued = []

        def made(ctx_, c, name):
            units.put(led, "ADAS-9", "aw", {"node": "rc_node", "package": "app/atom/rc"})
            return {"aw_tasks": ["rc_node: [ADAS-9](u)"], "ticket": "ADAS-9"}

        with (
            mock.patch.object(AW, "take_task", side_effect=made) as tt,
            mock.patch.object(A, "fetch", return_value=SimpleNamespace(ref="r", _git=lambda *a: "c0ffee")),
            mock.patch.object(A, "passport", return_value=pas),
            mock.patch.object(AW.status, "say", lambda *a: None),
            mock.patch.object(ACT, "queue_task", lambda c, to, k, req: queued.append(k)),
        ):
            r = AW.take_migrate(ctx, Call(arg="rc", to=TO))
            r2 = AW.take_migrate(ctx, Call(arg="rc", to=TO))
        self.assertEqual((r["aw_migrate"], r2["aw_migrate"]), ("ADAS-9", "ADAS-9"))
        tt.assert_called_once()  # второй раз задача уже есть — не заводим дубль


class TestPassportFacts(unittest.TestCase):
    def test_proto_types_and_includes(self):
        proto = "message VehicleAssistRcState {\n}\nmessage VehicleAssistRcAvailableCommand {\n}\n"
        got = A.proto_types(["/assist/rcState", "/assist/rc/availableCommand", "/assist/rc/nope"], proto)
        self.assertEqual(
            got,
            {
                "/assist/rcState": "VehicleAssistRcState",
                "/assist/rc/availableCommand": "VehicleAssistRcAvailableCommand",
                "/assist/rc/nope": "",
            },
        )
        src = FakeSrc({"app/x/atom_app/rc.cpp": '#include "common/node.hpp"\n#include "rc.h"\n#include "ft_osa.h"\n'})
        tree = ["app/x/common/node.hpp", "app/x/atom_app/rc.h"]
        self.assertEqual(
            A.include_dirs(src, ["app/x/atom_app/rc.cpp"], tree), (["app/x", "app/x/atom_app"], ["ft_osa.h"])
        )


class TestLockUpdate(unittest.TestCase):
    def test_deps_change_triggers_lock(self):
        from orchestrator.core.services.vcs import repo as R

        d = tempfile.mkdtemp()
        _git(d, "init", "-q")
        os.makedirs(os.path.join(d, "conan"))
        os.makedirs(os.path.join(d, "app/atom/rc"))
        for f in ("conan/conanfile.py", "app/atom/rc/conanfile.py", "x.cpp"):
            open(os.path.join(d, f), "w").write("a\n")
        _git(d, "add", "-A")
        _git(d, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base")
        self.assertFalse(R.needs_lock_update(d))
        open(os.path.join(d, "x.cpp"), "w").write("b\n")
        self.assertFalse(R.needs_lock_update(d))  # код — не зависимости
        os.makedirs(os.path.join(d, "app/atom/rc/src"))
        open(os.path.join(d, "app/atom/rc/src/node.cpp"), "w").write("b\n")
        self.assertTrue(R.needs_lock_update(d))  # исходник пакета в репе: ревизия рецепта — хеш исходников
        os.remove(os.path.join(d, "app/atom/rc/src/node.cpp"))
        os.makedirs(os.path.join(d, "app/atom/adapter"))
        open(os.path.join(d, "app/atom/adapter/a.cpp"), "w").write("b\n")
        self.assertFalse(R.needs_lock_update(d))  # app/atom без conanfile — не пакет
        open(os.path.join(d, "app/atom/rc/conanfile.py"), "w").write("b\n")
        self.assertTrue(R.needs_lock_update(d))  # рецепт пакета в репе


class TestAwTaskRetry(unittest.TestCase):
    """27.11 (ревью): сбой на второй ноде не повторяет весь ход — первый тикет не заводится дважды."""

    def test_second_node_failure(self):
        import tempfile
        from types import SimpleNamespace

        from orchestrator.agents.chat import aw as AW
        from orchestrator.core.context import Context, Logger
        from orchestrator.core.ledger import Ledger
        from orchestrator.core.settings import Settings

        created = []

        def create(*a, **kw):
            if len(created) == 1:
                raise OSError("Jira 502")
            created.append(a[2])
            return "ADAS-9"

        jira = SimpleNamespace(create=create, assign=lambda *a: None, search=lambda *a, **k: [])
        led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        ctx = Context(
            Settings({}), SimpleNamespace(jira=jira, gitlab=stub_gitlab()), led, Logger(quiet=True), dry_run=False
        )
        sent = []
        passport = {"var": "rc_node", "class": "atom::RcNode"}
        with (
            mock.patch.object(AW.aw_migration, "fetch", return_value=SimpleNamespace(show=lambda path: "")),
            mock.patch.object(AW, "_names", return_value=["rc", "blackbox"]),
            mock.patch.object(AW.aw_migration, "passport", side_effect=lambda src, n, main: {**passport, "var": n}),
            mock.patch.object(AW.aw_migration, "gate", return_value={"ok": False, "verdict": "todo"}),
            mock.patch.object(AW.aw_migration, "render_passport", return_value=""),
            mock.patch.object(AW, "default_package", return_value=""),
            mock.patch.object(AW.status, "say", lambda c, to, t: sent.append(t)),
        ):
            out = AW.take_task(ctx, Call(arg="rc, blackbox", to={"mm": {"post_id": "p1"}}))
        self.assertEqual(len(created), 1)
        self.assertTrue(led.done("chat", "p1"))
        self.assertIn("blackbox: не завёл", sent[0])
        self.assertEqual(out["ticket"], "ADAS-9")
