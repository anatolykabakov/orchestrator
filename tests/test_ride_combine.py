"""Совмещение пакета в накате (agents/ride/ride_combine): их пин + мой MR одной сборкой."""

import os
import subprocess
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents.ride import ride_bot as RB
from orchestrator.agents.ride import ride_combine as RC
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.core.services import units

MASTER = 'self.requires("navigation/0.16.0@atom/stable")\n'
RIDE = 'self.requires("navigation/0.16.0-193-g4495d66@atom/temp")\n'
POST = {"version": "2026.47.3", "branch": "test/2026.47.3", "deadline": "16:30", "ts": time.time()}


def _git(cwd, *a):
    r = subprocess.run(["git", "-C", cwd, *a], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def _work(sha="s418"):
    mr = {"id": "g/navigation!418", "project": "g/navigation", "iid": 418, "sha": sha, "target": "dev"}
    return {"adcu": None, "pkgs": [{"mr": mr, "refs": ["navigation/0.16.0-2-gabc1234@atom/mr-418"]}], "title": "x"}


class TestPlan(unittest.TestCase):
    def test_only_pins_taken_by_others(self):
        got = RC.plan(RIDE, MASTER, _work())
        self.assertEqual(
            [(i["pkg"], i["their"]) for i in got], [("navigation", "navigation/0.16.0-193-g4495d66@atom/temp")]
        )
        self.assertEqual(RC.plan(MASTER, MASTER, _work()), [])  # в накате как в master — не чужое
        self.assertEqual(RC.branch_name("2026.47.3", "ADAS-1", "navigation"), "temp/ride-2026.47.3-ADAS-1-navigation")


class TestCombineGit(unittest.TestCase):
    """Их коммит (ветка temp, отстала от dev) + коммиты моего MR cherry-pick'ом, push в репу пакета."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.origin = os.path.join(self.tmp, "origin")
        os.makedirs(self.origin)
        _git(self.origin, "init", "-q", "-b", "dev")
        for k, v in (("user.email", "t@t"), ("user.name", "t")):
            _git(self.origin, "config", k, v)
        self._commit("base.txt", "base\n", "base")
        _git(self.origin, "checkout", "-qb", "temp/ivan")
        self.their = self._commit("ivan.txt", "da/acc\n", "ivan: da/acc")
        _git(self.origin, "checkout", "-q", "dev")
        self._commit("dev.txt", "dev moved on\n", "dev: other work")  # dev ушёл вперёд — слияние тянуло бы его
        _git(self.origin, "checkout", "-qb", "mr418")
        self._commit("ours.txt", "input_status\n", "ours 1")
        self._commit("ours2.txt", "fmt\n", "ours 2")
        _git(self.origin, "update-ref", "refs/merge-requests/418/head", "mr418")
        _git(self.origin, "checkout", "-q", "dev")
        self.base = os.path.join(self.tmp, "clone")
        subprocess.run(["git", "clone", "-q", self.origin, self.base], check=True)
        self.led = Ledger(os.path.join(self.tmp, "l.sqlite3"))
        self.reports = []

    def _commit(self, name, text, msg):
        with open(os.path.join(self.origin, name), "w") as f:
            f.write(text)
        _git(self.origin, "add", "-A")
        _git(self.origin, "commit", "-qm", msg)
        return _git(self.origin, "rev-parse", "HEAD")

    def _ctx(self):
        c = Context(
            Settings({}),
            SimpleNamespace(gitlab=SimpleNamespace()),
            self.led,
            Logger(quiet=True),
            dry_run=False,
            run_id="r",
        )
        c.report = lambda target, text, once="": self.reports.append(text)
        return c

    def _run(self, their):
        item = {
            "pkg": "navigation",
            "their": f"navigation/0.16.0-1-g{their[:7]}@atom/temp",
            "ours": "o",
            "mr": _work()["pkgs"][0]["mr"],
        }
        with (
            mock.patch("orchestrator.core.services.vcs.repo.ensure_repo", return_value=self.base),
            mock.patch("orchestrator.core.services.vcs.repo.git_authurl", return_value=None),
            mock.patch("orchestrator.agents.shared.session.lockdir", return_value=self.tmp),
        ):
            return RC.run_combine(self._ctx(), {"unit": "ADAS-1", "post": POST, "item": item}), item

    def test_cherry_picks_mr_commits_onto_their_commit(self):
        r, item = self._run(self.their)
        self.assertTrue(r.get("ok"), r)
        branch = "temp/ride-2026.47.3-ADAS-1-navigation"
        files = _git(self.origin, "ls-tree", "--name-only", branch).split()
        self.assertEqual(sorted(files), ["base.txt", "ivan.txt", "ours.txt", "ours2.txt"])  # без dev.txt
        _git(self.origin, "merge-base", "--is-ancestor", self.their, branch)  # их правки внутри
        ent = RC.entry(self._ctx(), "ADAS-1", RC.ckey("2026.47.3", item))
        self.assertEqual(ent["status"], "pushed")

    def test_their_build_already_contains_mr(self):
        # Иван сам собрал «его коммит + мой MR» — совмещать нечего, их пин и есть совмещение
        _git(self.origin, "checkout", "-q", "temp/ivan")
        for c in _git(self.origin, "rev-list", "--reverse", "dev..mr418").split():
            _git(self.origin, "cherry-pick", c)
        their = _git(self.origin, "rev-parse", "HEAD")
        _git(self.origin, "checkout", "-q", "dev")
        r, item = self._run(their)
        self.assertEqual(r, {"ok": True, "same": True})
        ent = RC.entry(self._ctx(), "ADAS-1", RC.ckey("2026.47.3", item))
        self.assertEqual((ent["status"], ent["ref"]), ("published", item["their"]))
        self.assertNotIn("temp/ride-2026.47.3-ADAS-1-navigation", _git(self.origin, "branch"))

    def test_conflict_reported_not_pushed(self):
        _git(self.origin, "checkout", "-q", "temp/ivan")
        their = self._commit("ours.txt", "ivan's version\n", "ivan touched the same file")
        _git(self.origin, "checkout", "-q", "dev")
        r, item = self._run(their)
        self.assertIn("конфликт", r["refused"])
        self.assertNotIn("temp/ride-2026.47.3-ADAS-1-navigation", _git(self.origin, "branch"))
        self.assertTrue(any("не совместил" in t for t in self.reports))


class TestAdvanceAndBot(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        self.played = []
        self.pub = {"status": "none", "refs": []}
        self.gl = SimpleNamespace(
            raw_file=lambda project, path, ref: RIDE,
            tag_published=lambda project, tag, names: self.pub,
            _enc=lambda p: p,
            cli=SimpleNamespace(json=self._api),
            _pipeline_jobs=lambda project, pid: [{"id": 9, "name": "cpp_publish", "status": "manual"}],
        )

    def _api(self, method, path, body=None):
        if method == "POST":
            self.played.append(path)
            return {}
        return [{"id": 1}]

    def ctx(self):
        c = Context(
            Settings({}), SimpleNamespace(gitlab=self.gl), self.led, Logger(quiet=True), dry_run=False, run_id="r"
        )
        c.report = lambda *a, **k: None
        return c

    def test_bot_waits_combines_then_substitutes(self):
        ctx = self.ctx()
        c = {"key": "ADAS-1", "work": _work()}
        with (
            mock.patch.object(RB, "master_conanfile", return_value=MASTER),
            mock.patch.object(RC, "queue_combine") as q,
        ):
            self.assertFalse(RB._combined(ctx, POST, c))  # совмещения ещё нет — поставить и ждать
            q.assert_called_once()
            item = q.call_args[0][3]
            k = RC.ckey(POST["version"], item)
            RC._save(
                ctx,
                "ADAS-1",
                k,
                {"status": "pushed", "branch": "temp/ride-x", "sha": "f00ba7" * 7, "project": "g/navigation"},
            )
            self.assertFalse(RB._combined(ctx, POST, c))  # собирается: ручную публикацию нажали
            self.assertEqual(self.played, ["/api/v4/projects/g/navigation/jobs/9/play"])
            self.pub = {"status": "success", "refs": ["navigation/0.16.0-194-gf00ba7f@atom/temp"]}
            self.assertTrue(RB._combined(ctx, POST, c))
        self.assertEqual(c["work"]["pkgs"][0]["refs"], ["navigation/0.16.0-194-gf00ba7f@atom/temp"])
        self.assertEqual(c["work"]["combined"], {"navigation": "navigation/0.16.0-193-g4495d66@atom/temp"})
        self.assertEqual(units.get(self.led, "ADAS-1", "ride")["combine"][k]["status"], "published")


class TestRideText(unittest.TestCase):
    def test_links_and_no_doubled_ticket(self):
        # 19.11: «ADAS-54976: ADAS-54976: …» и голые URL в посте бота
        r = {"mr": "g/adcu!2930", "host": "https://gl", "mr_ids": ["g/adcu!2918"], "nodes": ["rc_node"]}
        head = RB.ride_text(r, {}, "ADAS-1", "ADAS-1: перевод rc", jira="https://jira").split("\n")[0]
        self.assertEqual(
            head,
            "[ADAS-1](https://jira/browse/ADAS-1) — перевод rc ([adcu!2918](https://gl/g/adcu/-/merge_requests/2918))"
            " → MR в накат [adcu!2930](https://gl/g/adcu/-/merge_requests/2930)",
        )


if __name__ == "__main__":
    unittest.main()
