"""Задача = одна сессия opencode (docs/archive/task_session_plan.md): ключи, тёплый/холодный старт, роли."""

import os
import subprocess
import tempfile
import unittest
import unittest.mock
from types import SimpleNamespace

from orchestrator.agents.shared import session as taskctx
from orchestrator.agents.autofix.triage import triage_turn
from orchestrator.agents.chat.gitlab_chat import chat_one as handle_one
from orchestrator.agents.review.one import review_one
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.core.services import FakeGitlab, ensure_repo
from orchestrator.core.services.engines.base import EngineBase


class RecOpencode(EngineBase):
    """Пишет вызовы; «знает» сессии, которые сам выдал или которые переданы в known."""

    def __init__(self, known=(), json_data=None, on_run=None):
        self.calls = []
        self.known = set(known)
        self.json_data = json_data or {}
        self.on_run = on_run
        self._n = 0

    def _sid(self, resume):
        if resume:
            return resume
        self._n += 1
        sid = f"ses_new{self._n}"
        self.known.add(sid)
        return sid

    def ask(self, prompt, *, model=None, timeout=None):
        return '{"findings": []}'

    def run(self, prompt, *, cwd, agent=None, resume="", model=None, timeout=None, stream_path="", fork=False):
        self.calls.append({"prompt": prompt, "cwd": cwd, "agent": agent, "resume": resume, "fork": fork})
        if self.on_run:
            self.on_run()
        return "=== context ===\nсделано: X; решение: float", self._sid(resume)

    def run_json(self, prompt, *, cwd, agent=None, resume="", **kw):
        self.calls.append(
            {"prompt": prompt, "cwd": cwd, "agent": agent, "resume": resume, "fork": kw.get("fork", False)}
        )
        return self.json_data, self._sid(resume)

    def session_exists(self, sid, cwd):
        return sid in self.known

    def dump_session(self, sid, cwd, dest):
        return ""


def _git(path, *args):
    subprocess.run(["git", "-C", path, *args], capture_output=True, text=True, check=True)


def _repo(path):
    os.makedirs(path, exist_ok=True)
    _git(path, "init", "-q", "-b", "master")
    with open(os.path.join(path, "src.txt"), "w") as f:
        f.write("value = x\n")
    _git(path, "add", "-A")
    _git(path, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")


MR = {
    "id": "g/lmb!151",
    "project": "g/lmb",
    "branch": "fix/ADAS-1",
    "mine": True,
    "sha": "bbbbbbbbbbbb",
    "web_url": "https://gl/g/lmb/-/merge_requests/151",
    "description": "EKF cov",
    "threads": [{"id": "t0", "path": "ekf.cpp", "line": 180, "text": "вынеси константу", "resolved": True}],
}


class TaskSessionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="orc_ts_")
        self.ws = os.path.join(self.tmp, "atom")
        os.makedirs(os.path.join(self.ws, "lmb"))
        os.makedirs(os.path.join(self.tmp, "var"))
        self.settings = Settings({"workspace": self.ws, "checkouts": {"g/lmb": os.path.join(self.ws, "lmb")}})
        self.ledger = Ledger(os.path.join(self.tmp, "var", "ledger.sqlite3"))
        os.environ.pop("ORC_SESSION_FRESH", None)

    def ctx(self, oc, gl=None, dry=False, run_id="r1"):
        services = SimpleNamespace(
            engine=oc,
            gitlab=gl or FakeGitlab([]),
            jira=SimpleNamespace(search=lambda q: [{"summary": "ковариация позиции", "description": "добавить cov"}]),
            usecase_runbooks=SimpleNamespace(get=lambda *_: "", item=lambda p: (p, "", "")),
            runbooks=SimpleNamespace(get=lambda *_: "", item=lambda p: (p, "", "")),
        )
        return Context(
            settings=self.settings,
            services=services,
            ledger=self.ledger,
            log=Logger(quiet=True),
            dry_run=dry,
            run_id=run_id,
        )

    # --- ключи и тёплый/холодный старт ------------------------------------
    def test_session_key_by_ticket_or_mr(self):
        self.assertEqual(taskctx.session_key(MR), "opencode.session.ADAS-1")
        self.assertEqual(taskctx.session_key({**MR, "mine": False}), "opencode.session.mr-g-lmb-151")
        self.assertEqual(taskctx.session_key({**MR, "branch": "feat"}), "opencode.session.mr-g-lmb-151")
        self.assertEqual(taskctx.session_key(ticket="ADAS-2"), "opencode.session.ADAS-2")

    def test_task_session_warm_only_if_opencode_knows_it(self):
        key = "opencode.session.ADAS-1"
        self.ledger.set_state(key, "ses_old")
        self.assertEqual(taskctx.task_session(self.ctx(RecOpencode(known={"ses_old"})), key), "ses_old")
        self.assertEqual(taskctx.task_session(self.ctx(RecOpencode()), key), "")

    def test_fresh_starts_cold_once_per_run(self):
        key = "opencode.session.ADAS-1"
        self.ledger.set_state(key, "ses_old")
        ctx = self.ctx(RecOpencode(known={"ses_old"}), run_id="fresh-run")
        os.environ["ORC_SESSION_FRESH"] = "1"
        try:
            self.assertEqual(taskctx.task_session(ctx, key), "")
            self.assertEqual(taskctx.task_session(ctx, key), "ses_old")  # дальше — резюм
        finally:
            os.environ.pop("ORC_SESSION_FRESH", None)

    def test_cold_start_bootstraps_context_in_workspace(self):
        oc = RecOpencode()
        key = taskctx.session_key(MR)
        sid, prefix = taskctx.open_task_session(self.ctx(oc), key, "ADAS-1", MR, "t")
        self.assertEqual((sid, prefix), ("ses_new1", ""))
        call = oc.calls[0]
        self.assertEqual(call["agent"], taskctx.READER)
        self.assertEqual(call["cwd"], os.path.realpath(self.ws))
        for part in ("ADAS-1: ковариация позиции", "g/lmb!151", "каталог lmb/", "вынеси константу"):
            self.assertIn(part, call["prompt"])
        self.assertIn("=== context ===", call["prompt"])
        self.assertEqual(self.ledger.get_state(key), "ses_new1")
        self.assertIn("решение: float", self.ledger.get_state("task.ADAS-1.context"))
        self.assertEqual(self.ledger.get_state("task.ADAS-1.seen.g/lmb!151"), MR["sha"])

    def test_warm_start_reports_foreign_commits(self):
        key = taskctx.session_key(MR)
        self.ledger.set_state(key, "ses_old")
        self.ledger.set_state("task.ADAS-1.seen.g/lmb!151", "aaaaaaaaaaaa")
        oc = RecOpencode(known={"ses_old"})
        sid, prefix = taskctx.open_task_session(self.ctx(oc), key, "ADAS-1", MR, "t")
        self.assertEqual(sid, "ses_old")
        self.assertEqual(oc.calls, [])  # тёплая — без хода восстановления
        self.assertIn("aaaaaaaa..bbbbbbbb", prefix)
        self.assertEqual(self.ledger.get_state("task.ADAS-1.seen.g/lmb!151"), MR["sha"])

    # --- роли ---------------------------------------------------------------
    def test_gitlab_comments_triage_resumes_task_session(self):
        key = taskctx.session_key(MR)
        self.ledger.set_state(key, "ses_task")
        oc = RecOpencode(known={"ses_task"}, json_data={"items": [{"n": 1, "verdict": "human"}]})
        threads = [{"id": "t1", "path": "ekf.cpp", "line": 220, "text": "почему float"}]
        out, _ = triage_turn(self.ctx(oc), MR, threads, "lmb", taskctx.task_session(self.ctx(oc), key))
        self.assertEqual(out[0].verdict, "human")
        self.assertEqual(len(oc.calls), 1)
        call = oc.calls[0]
        self.assertEqual(
            (call["resume"], call["agent"], call["cwd"]),
            ("ses_task", taskctx.DEV, os.path.realpath(self.ws)),  # одна роль на сессию (аудит 21.11)
        )
        self.assertIn("#1 [ekf.cpp:220]", call["prompt"])

    def test_review_keeps_own_session(self):
        self.ledger.set_state("opencode.session.ADAS-1", "ses_task")
        oc = RecOpencode(known={"ses_task"})
        gl = FakeGitlab([{**MR, "diff": "+++ b/ekf.cpp\n+x", "mine": False}])
        review_one(self.ctx(oc, gl, dry=True), gl.mrs[0])
        self.assertEqual(oc.calls[0]["resume"], "")
        self.assertEqual(self.ledger.get_state("opencode.session.ADAS-1"), "ses_task")  # ревью — не в сессии задачи

    def _chat_item(self, mr):
        return {"mr": mr, "id": "d1", "text": "@qwen почему float?", "last_note_id": "n1"}

    def test_gitlab_chat_in_my_mr_uses_task_session_read_only(self):
        self.ledger.set_state("opencode.session.ADAS-1", "ses_task")
        oc = RecOpencode(known={"ses_task"})
        handle_one(self.ctx(oc, dry=True), self._chat_item(MR))
        call = oc.calls[0]
        self.assertEqual(
            (call["resume"], call["agent"], call["cwd"]),
            ("ses_task", taskctx.READER, os.path.realpath(self.ws)),
        )
        self.assertTrue(call["fork"])  # dry с резюмом — чат в форке сессии задачи

    def test_gitlab_chat_in_foreign_mr_keeps_thread_session(self):
        self.ledger.set_state("opencode.session.ADAS-1", "ses_task")
        oc = RecOpencode(known={"ses_task"})
        handle_one(self.ctx(oc, dry=True), self._chat_item({**MR, "mine": False}))
        self.assertEqual(oc.calls[0]["resume"], "")
        self.assertEqual(self.ledger.get_state("opencode.session.ADAS-1"), "ses_task")
        # dry: сессия треда в ledger не пишется (аудит ponytail, остаток H6) — живой прогон её заведёт
        self.assertIsNone(self.ledger.get_state("opencode.session.glthread-g-lmb-151-d1"))

    # --- кодер и общий workspace -------------------------------------------
    def test_coder_turn_nudges_once_when_no_edits(self):
        repo = os.path.join(self.ws, "lmb")
        _repo(repo)
        oc = RecOpencode()
        taskctx.coder_turn(self.ctx(oc), "поправь", key="k", sid="", repo_path=repo, tag="t")
        self.assertEqual(len(oc.calls), 2)
        self.assertIn("Ты не внёс", oc.calls[1]["prompt"])
        self.assertEqual(oc.calls[1]["resume"], "ses_new1")
        self.assertEqual({c["agent"] for c in oc.calls}, {taskctx.DEV})

    def test_coder_turn_no_nudge_when_edited(self):
        repo = os.path.join(self.ws, "lmb")
        _repo(repo)

        def edit():
            with open(os.path.join(repo, "src.txt"), "w") as f:
                f.write("value = y\n")

        oc = RecOpencode(on_run=edit)
        taskctx.coder_turn(self.ctx(oc), "поправь", key="k", sid="", repo_path=repo, tag="t")
        self.assertEqual(len(oc.calls), 1)

    def test_ensure_repo_keeps_uncommitted_work_on_other_branch(self):
        repo = os.path.join(self.ws, "lmb")
        _repo(repo)
        _git(repo, "branch", "fix/ADAS-1")
        with open(os.path.join(repo, "src.txt"), "w") as f:
            f.write("value = manual\n")  # ручная работа на master
        gl = SimpleNamespace(host=lambda: "gl", token=lambda: "pat", live=False)
        ensure_repo(self.settings, gl, "g/lmb", "fix/ADAS-1")  # демон — в своём клоне .orc/lmb
        with open(os.path.join(repo, "src.txt")) as f:
            self.assertEqual(f.read(), "value = manual\n")
        head = subprocess.run(["git", "-C", repo, "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True)
        self.assertEqual(head.stdout.strip(), "master")


if __name__ == "__main__":
    unittest.main()


class TestDryForks(unittest.TestCase):
    def test_dry_coder_turn_forks_and_keeps_ledger(self):
        import os
        import tempfile
        from types import SimpleNamespace
        from orchestrator.agents.shared import session as T
        from orchestrator.core.context import Context, Logger
        from orchestrator.core.ledger import Ledger
        from orchestrator.core.settings import Settings

        class Eng(EngineBase):
            name = "opencode"

            def __init__(self):
                self.calls = []

            def run(self, prompt, **kw):
                self.calls.append(kw)
                return "ok", "ses_fork"

            def dump_session(self, *a):
                return ""

        tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(tmp, "traces"))
        led = Ledger(os.path.join(tmp, "l.sqlite3"))
        led.set_state("opencode.session.ADAS-1", "ses_live")
        eng = Eng()
        ctx = Context(Settings({"workspace": tmp}), SimpleNamespace(engine=eng), led, Logger(quiet=True), dry_run=True)
        with unittest.mock.patch.object(T, "_has_changes", return_value=True):
            T.coder_turn(ctx, "p", key="opencode.session.ADAS-1", sid="ses_live", repo_path=tmp, tag="t", eng=eng)
        self.assertTrue(eng.calls[0].get("fork"))
        self.assertEqual(led.get_state("opencode.session.ADAS-1"), "ses_live")  # живой sid не заменён форком


class TestProtectedGuard(unittest.TestCase):
    def test_edit_outside_own_clone_is_caught(self):
        import os
        import subprocess
        import tempfile
        from types import SimpleNamespace
        from orchestrator.agents.shared import session as T
        from orchestrator.core.context import Context, Logger
        from orchestrator.core.errors import SkipItem
        from orchestrator.core.ledger import Ledger
        from orchestrator.core.settings import Settings

        ws = tempfile.mkdtemp()
        for name in ("manual", "own"):
            d = os.path.join(ws, name)
            os.makedirs(d)
            subprocess.run(["git", "init", "-q", d], check=True)
        ctx = Context(
            Settings({"workspace": ws}), SimpleNamespace(), Ledger(":memory:"), Logger(quiet=True), dry_run=False
        )
        before = T.protected_snapshot(ctx)
        open(os.path.join(ws, "own", "ok.txt"), "w").write("x")
        T.protected_check(ctx, before, "t", allow=os.path.join(ws, "own"))  # свой клон — можно
        open(os.path.join(ws, "manual", "bad.txt"), "w").write("x")
        with self.assertRaises(SkipItem):
            T.protected_check(ctx, before, "t", allow=os.path.join(ws, "own"))
        self.assertIn("вне своего клона", ctx.reports[-1])
