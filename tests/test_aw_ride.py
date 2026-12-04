"""Накат AW (care/aw_ride): пост в ~adas-aw, гейт MR из треда, ветка appware, MR в накат adcu."""

import json
import os
import subprocess
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents.care.ride import aw_ride as AW
from orchestrator.agents.care.ride import ride_bot
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings

ADCU = "adas/mw/adcu/adcu_soc_sw"
POST = {
    "post_id": "p0",
    "channel_id": "c",
    "ts": time.time(),
    "version": "2026.47.4",
    "branch": "test/2026.47.4",
    "deadline": "16:30",
}


def _git(cwd, *a):
    r = subprocess.run(["git", "-C", cwd, *a], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


class _Gl:
    def __init__(self):
        self.mrs, self.approvals, self.changes = {}, {}, {}

    def _enc(self, p):
        return p

    def json(self, method, path, body=None):
        iid = path.split("merge_requests/")[-1].split("/")[0].split("?")[0]
        if path.endswith("/approvals"):
            return self.approvals.get(iid, {})
        if path.endswith("/changes"):
            return self.changes.get(iid, {})
        return self.mrs.get(iid, {})


class _Base(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        self.gl = _Gl()
        self.gl.cli = SimpleNamespace(json=self.gl.json)
        self.said = []

    def ctx(self):
        c = Context(
            Settings({}),
            SimpleNamespace(gitlab=self.gl, opencode=object()),
            self.led,
            Logger(quiet=True),
            dry_run=False,
            run_id="r",
        )
        c.report = lambda *a, **k: None
        return c

    def mr(self, iid, **kw):
        m = {
            "state": "opened",
            "draft": False,
            "target_branch": "master",
            "has_conflicts": False,
            "title": f"MR {iid}",
            "sha": "s",
            "source_branch": f"b{iid}",
            "web_url": "",
            "author": {"username": "dev"},
            "head_pipeline": {"status": "success"},
            **kw,
        }
        self.gl.mrs[str(iid)] = m
        self.gl.approvals[str(iid)] = {"approved_by": [{"user": {"username": "lead"}}], "approvals_left": 0}


class TestGate(_Base):
    def test_ready_mr_passes(self):
        self.mr(10)
        mr, why = AW.gate(self.ctx(), f"{ADCU}!10")
        self.assertEqual((why, mr["iid"]), ("", 10))

    def test_each_gate(self):
        for iid, kw, want in (
            (1, {"draft": True}, "Draft"),
            (2, {"head_pipeline": {"status": "failed"}}, "пайплайн не зелёный"),
            (3, {"has_conflicts": True}, "конфликт"),
            (4, {"target_branch": "dev"}, "не в master"),
        ):
            self.mr(iid, **kw)
            self.assertIn(want, AW.gate(self.ctx(), f"{ADCU}!{iid}")[1])
        self.mr(5)
        self.gl.approvals["5"] = {"approved_by": [], "approvals_left": 1}
        self.assertEqual(AW.gate(self.ctx(), f"{ADCU}!5")[1], "нет апрувов")
        self.assertIn("appware, adcu и его сабмодулей", AW.gate(self.ctx(), "adas/other!1")[1])

    def test_submodule_mr_rides_as_submodule_bump(self):
        """03.12 atom_addon!346 (пулы DA): «не беру — беру MR appware и adcu»; сабмодуль adcu — берём, в накат adcu
        едет работой subs (сдвиг ссылки на голову MR), а не squash в adcu."""
        addon = "adas/mw/adcu/ft_project_atom_addon"
        self.mr(346, title="ADAS-55840: пулы DA")
        with mock.patch("orchestrator.agents.care.ride.ride_pin.sub_paths", return_value={addon: "depend/atom_addon"}):
            mr, why = AW.gate(self.ctx(), f"{addon}!346")
        self.assertEqual((why, mr["sub_path"]), ("", "depend/atom_addon"))
        st = {"post": POST, "post_id": "p", "links": {mr["id"]: {"ok": True, "mr": mr, "by": "me"}}}
        with mock.patch.object(ride_bot, "queue_merge") as q, mock.patch.object(AW, "_say") as say:
            AW._queue_adcu(self.ctx(), "2026.47.4", st, ref="")
        c = q.call_args[0][2]
        self.assertEqual(c["key"], "ADAS-55840")
        self.assertEqual(c["work"]["adcu"], None)
        self.assertEqual(c["work"]["subs"], [{"mr": mr, "path": "depend/atom_addon"}])
        self.assertIn("сабмодуль depend/atom_addon: ft_project_atom_addon!346", say.call_args[0][1])

    def test_appware_public_headers_go_through_abi(self):
        self.mr(7)
        self.gl.changes["7"] = {"changes": [{"new_path": "include/aw/node.h", "diff": "+ int added_member;"}]}
        with mock.patch.object(AW.work, "turn", return_value=({"compatible": False, "why": "раскладка Node"}, "")):
            self.assertEqual(AW.gate(self.ctx(), f"{AW.APPWARE}!7")[1], "ABI: раскладка Node")
        self.gl.changes["7"] = {"changes": [{"new_path": "src/node.cpp", "diff": "+x"}]}
        with mock.patch.object(AW.work, "turn") as turn:
            self.assertEqual(AW.gate(self.ctx(), f"{AW.APPWARE}!7")[1], "")
            turn.assert_not_called()  # только src — модель не нужна


class TestFlow(_Base):
    def _thread(self, posts):
        self.posts = posts

    def ctx(self):
        c = super().ctx()
        c.services.mattermost = SimpleNamespace(thread=lambda root: self.posts)
        return c

    def test_post_then_collect_then_build_queued(self):
        self.posts = []
        with (
            mock.patch.object(AW, "_say", side_effect=lambda ctx, text, root="": self.said.append(text) or "root1"),
            mock.patch.object(AW, "minutes_left", return_value=50),
        ):
            self.assertTrue(AW.one(self.ctx(), POST)["posted"])
            self.assertIn("Накат AW (2026.47.4)", self.said[0])
            self.mr(10)
            self.mr(11, draft=True)
            self.posts = [
                {"post_id": "root1", "text": "пост", "author": "me"},
                {
                    "post_id": "r1",
                    "author": "dev",
                    "text": f"https://gl/{ADCU}/-/merge_requests/10 и " f"https://gl/{ADCU}/-/merge_requests/11",
                },
            ]
            AW.one(self.ctx(), POST)
        self.assertEqual(
            self.said[1:], ["@dev adcu_soc_sw!10: беру в накат", "@dev adcu_soc_sw!11: не беру — MR в Draft"]
        )
        with (
            mock.patch.object(AW, "_say", side_effect=lambda ctx, text, root="": self.said.append(text) or ""),
            mock.patch.object(AW, "minutes_left", return_value=-1),
        ):
            self.assertEqual(AW.one(self.ctx(), POST)["phase"], "build")
        self.assertEqual([w["kind"] for w in self.led.work_items("queued")], [AW.BUILD_KIND])

    def test_adcu_only_ride_goes_to_ride_bot(self):
        st = {
            "post": POST,
            "post_id": "root1",
            "phase": "build",
            "links": {
                f"{ADCU}!10": {
                    "ok": True,
                    "by": "dev",
                    "mr": {"id": f"{ADCU}!10", "project": ADCU, "iid": 10, "title": "ADAS-7: правка AW"},
                }
            },
        }
        AW._save(self.ctx(), POST["version"], st)
        with mock.patch.object(AW, "_say", side_effect=lambda ctx, text, root="": self.said.append(text) or ""):
            AW.run_build(self.ctx(), {"version": POST["version"]})
        rows = [w for w in self.led.work_items("queued") if w["kind"] == ride_bot.RIDE_KIND]
        self.assertEqual(len(rows), 1)
        p = json.loads(rows[0]["payload"])
        self.assertEqual((p["key"], p["work"]["adcu"]["id"]), ("ADAS-7", f"{ADCU}!10"))
        self.assertEqual(p["reply_to"]["root"], "root1")


class TestBranch(_Base):
    def setUp(self):
        super().setUp()
        tmp = tempfile.mkdtemp()
        self.origin = os.path.join(tmp, "origin")
        os.makedirs(self.origin)
        _git(self.origin, "init", "-q", "-b", "master")
        for k, v in (("user.email", "t@t"), ("user.name", "t")):
            _git(self.origin, "config", k, v)
        self._commit("a.txt", "base\n", "base")
        for iid, name, text in ((1, "x.txt", "one\n"), (2, "a.txt", "two\n"), (3, "a.txt", "three\n")):
            _git(self.origin, "checkout", "-qb", f"mr{iid}", "master")
            self._commit(name, text, f"mr {iid}")
            _git(self.origin, "update-ref", f"refs/merge-requests/{iid}/head", f"mr{iid}")
        _git(self.origin, "checkout", "-q", "master")
        self.base = os.path.join(tmp, "clone")
        subprocess.run(["git", "clone", "-q", self.origin, self.base], check=True)
        self.tmp = tmp

    def _commit(self, name, text, msg):
        with open(os.path.join(self.origin, name), "w") as f:
            f.write(text)
        _git(self.origin, "add", "-A")
        _git(self.origin, "commit", "-qm", msg)

    def test_squash_per_mr_conflict_dropped(self):
        items = [{"mr": {"id": f"{AW.APPWARE}!{i}", "iid": i, "title": f"MR {i}"}} for i in (1, 2, 3)]
        with (
            mock.patch("orchestrator.services.vcs.repo.ensure_repo", return_value=self.base),
            mock.patch("orchestrator.services.vcs.repo.git_authurl", return_value=None),
            mock.patch("orchestrator.services.vcs.repo.build_ok", return_value=True),
            mock.patch("orchestrator.agents.taskctx.lockdir", return_value=self.tmp),
            mock.patch.object(AW, "_resolve"),  # модель не разрешила — маркеры остались
        ):
            r = AW.build_branch(self.ctx(), "orc/aw-ride-2026.47.4", items, "AW-1")
        self.assertTrue(r["ok"], r)
        self.assertEqual(list(r["dropped"]), [f"{AW.APPWARE}!3"], r["dropped"])  # третий конфликтует со вторым
        log = _git(self.origin, "log", "--format=%s", "orc/aw-ride-2026.47.4").split("\n")
        self.assertEqual(log[:2], ["MR 2 (appware!2)", "MR 1 (appware!1)"])  # по коммиту на MR


if __name__ == "__main__":
    unittest.main()


class MergedAppwareGate(unittest.TestCase):
    """24.11 appware!374: влитый в master appware MR берётся в накат (ветка наката — от master), влитый adcu — нет."""

    def _ctx(self, proj_state):
        from types import SimpleNamespace

        cli = SimpleNamespace(
            json=lambda m, path, body=None: {
                "state": "merged",
                "target_branch": "master",
                "title": "t",
                "sha": "s",
                "source_branch": "b",
                "web_url": "u",
                "author": {"username": "r"},
            }
        )
        gl = SimpleNamespace(cli=cli, _enc=lambda p: p.replace("/", "%2F"))
        return SimpleNamespace(services=SimpleNamespace(gitlab=gl), settings={})

    def test_merged(self):
        from orchestrator.agents.care.ride import aw_ride as A

        mr, why = A.gate(self._ctx("merged"), f"{A.APPWARE}!374")
        self.assertEqual(why, "")
        self.assertTrue(mr["in_master"])


class TestRideWorksSubmodule(unittest.TestCase):
    """Обычный накат: MR сабмодуля adcu (atom_addon) — в работу тикета как subs, вместе с MR adcu того же ключа."""

    ADDON = "adas/mw/adcu/ft_project_atom_addon"

    def _ctx(self, mrs):
        gl = SimpleNamespace(
            open_mrs=lambda _=None: mrs,
            published=lambda mid, names: [],
            submodules=lambda project, ref: [{"path": "depend/atom_addon", "project": self.ADDON, "sha": "s"}],
        )
        led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        settings = Settings({"fix_pipeline": {"submodules": [self.ADDON]}})
        return Context(settings, SimpleNamespace(gitlab=gl), led, Logger(quiet=True), dry_run=False, run_id="r")

    def _mr(self, project, iid, status="success"):
        return {
            "id": f"{project}!{iid}",
            "project": project,
            "iid": iid,
            "title": "ADAS-55840: пулы DA",
            "branch": "orc/ADAS-55840",
            "mine": True,
            "pipeline": {"status": status},
        }

    def test_addon_and_adcu_mr_one_work(self):
        from orchestrator.agents.care.ride import ride_works as RW

        addon, adcu = self._mr(self.ADDON, 346), self._mr(ADCU, 2950)
        w = RW.works(self._ctx([addon, adcu]), "")["ADAS-55840"]
        self.assertEqual((w["adcu"], w["subs"]), (adcu, [{"mr": addon, "path": "depend/atom_addon"}]))
        self.assertEqual(RW.mrs_of(w), [adcu, addon])

    def test_red_addon_blocks_work(self):
        from orchestrator.agents.care.ride import ride_works as RW

        # MR adcu готов, аддон красный — ждёт вся работа (иначе в накат ушла бы её часть)
        ctx = self._ctx([self._mr(self.ADDON, 346, status="failed"), self._mr(ADCU, 2950)])
        self.assertEqual(RW.works(ctx, ""), {})
        self.assertIn("пайплайн failed", RW.works(ctx, "", include_blocked=True)["ADAS-55840"]["blocked"])
