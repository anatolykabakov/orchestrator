"""fix_pipeline: пустой MR не трогаем; отставший — ребейз."""

import os
import tempfile
import unittest
import unittest.mock
from types import SimpleNamespace

from orchestrator.agents.care.mr.pipeline import (
    ci as FP_ci,
    jobs as FP_jobs,
    one as FP,
    queue as FP_queue,
    rebase as FP_rebase,
)
from orchestrator.core.context import Context, Logger
from orchestrator.core.errors import SkipItem
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings, load_settings
from orchestrator.services import FakeGitlab

MR = {
    "id": "g/p!1",
    "project": "g/p",
    "title": "t",
    "author": "me",
    "mine": True,
    "threads": [],
    "target": "master",
    "behind": True,
    "ci": {"status": "success"},
    "diff": "",
}


class TestFixPipeline(unittest.TestCase):
    def _ctx(self, mr):
        tmp = tempfile.mkdtemp(prefix="fp_")
        os.makedirs(os.path.join(tmp, "traces"))
        gl = FakeGitlab([mr])
        ctx = Context(
            Settings(
                {
                    "workspace": tmp,
                    "state_dir": tmp,
                    "fix_pipeline": {"play_manual": {"g/p": ["build"], "*": ["cpp_publish"]}},
                }
            ),
            SimpleNamespace(gitlab=gl, git=None),
            Ledger(os.path.join(tmp, "ledger.sqlite3")),
            Logger(quiet=True),
        )
        ctx.lockdir = tmp
        return ctx, gl

    def test_infra_retry_capped_per_head(self):
        """Аудит ponytail (M4): «инфра»-перезапуск — не больше max_job_retries на head, дальше к человеку."""
        ctx, _ = self._ctx(MR)
        ctx.dry_run = False
        calls = []
        gl = SimpleNamespace(retry_pipeline=lambda mid: calls.append(mid))
        ci = {"status": "failed", "kind": "infra", "failed": ["cpp_publish"]}
        mr = {**MR, "sha": "abc"}
        FP_ci.do_ci(ctx, gl, mr, ci)
        FP_ci.do_ci(ctx, gl, mr, ci)
        with self.assertRaises(SkipItem) as e:
            FP_ci.do_ci(ctx, gl, mr, ci)
        self.assertIn("перезапусков", str(e.exception))
        self.assertEqual(len(calls), 2)

    def test_empty_mr_is_skipped_not_rebased(self):
        ctx, gl = self._ctx({**MR, "empty": True})
        with self.assertRaises(SkipItem) as e:
            FP.fix_pipeline_one(ctx, gl.get_mr("g/p!1"))
        self.assertIn("нет изменений", str(e.exception))
        self.assertEqual(gl.rebased, [])

    def test_behind_green_mr_not_rebased(self):
        """Отстал, но конфликта нет, CI зелёный, мержу не мешает — ребейз не гоняем (новый CI + сборка)."""
        ctx, gl = self._ctx(MR)
        with self.assertRaises(SkipItem):
            FP.fix_pipeline_one(ctx, gl.get_mr("g/p!1"))
        self.assertEqual(gl.rebased, [])

    def test_behind_mr_is_rebased(self):
        ctx, gl = self._ctx({**MR, "merge_status": "need_rebase"})
        with unittest.mock.patch.object(FP_rebase, "lockdir", return_value=tempfile.mkdtemp()):
            out = FP.fix_pipeline_one(ctx, gl.get_mr("g/p!1"))
        self.assertEqual(out["actions"], ["rebase"])

    def test_hil_jobs_retried_in_order_with_limit(self):
        """adcu !2819: auto_tests::neo-6 упал на стенде — перезапуск; гейт test-status — только после него."""
        jobs = [
            {"id": 1, "name": "auto_tests::neo-6", "status": "failed", "allow_failure": True},
            {"id": 2, "name": "test-status::neo 6/6", "status": "failed", "allow_failure": False},
        ]
        ctx, gl = self._ctx(
            {**MR, "behind": False, "ci": {"status": "failed", "failed": ["test-status::neo 6/6"]}, "jobs": jobs}
        )
        ctx.settings = Settings(
            {
                **ctx.settings.data,
                "fix_pipeline": {
                    **ctx.settings.data["fix_pipeline"],
                    "retry_jobs": {"g/*": ["auto_tests::neo-*", "test-status::neo*"]},
                    "max_job_retries": 1,
                },
            }
        )
        ctx.dry_run = False
        out = FP.fix_pipeline_one(ctx, gl.get_mr("g/p!1"))
        self.assertEqual((out["actions"], gl.retried), (["retry_job"], [("g/p!1", 1)]))
        # auto_tests идёт — гейт не трогаем, к кодеру тоже не идём
        self.assertIsNone(FP_jobs.need_retry(ctx, gl, gl.get_mr("g/p!1")))
        jobs = gl.jobs("g/p!1")  # джобы фейка (копия MR внутри FakeGitlab)
        jobs[0]["status"] = "success"
        self.assertEqual(FP_jobs.need_retry(ctx, gl, gl.get_mr("g/p!1"))["id"], 2)
        jobs[0]["status"] = "failed"  # снова упал — лимит 1 исчерпан, дальше человеку/кодеру
        jobs[1]["status"] = "success"
        self.assertIsNone(FP_jobs.need_retry(ctx, gl, gl.get_mr("g/p!1")))

    def test_failed_server_rebase_is_not_reported_done(self):
        """navigation!254: merge без конфликта, а серверный ребейз по коммитам упал — не «rebase сделан»,
        дальше локальный путь (здесь чекаута нет — честный отказ)."""
        ctx, gl = self._ctx({**MR, "merge_status": "need_rebase", "rebase_error": "Rebase failed: Rebase locally"})
        ctx.dry_run = False
        done, note = FP_rebase.rebase_branch(ctx, gl.get_mr("g/p!1"))
        self.assertFalse(done)
        self.assertIn("чекаута", note)
        self.assertEqual(gl.rebased, [])

    def test_unmergeable_lockfile_goes_to_merge_path(self):
        """Lockfile, не слившийся построчно при rebase, — в merge (lock берётся стороной MR и
        перегенерируется), как и конфликт в коде; раньше оба шли под «конфликт не в lockfile»."""
        from orchestrator.agents.care.mr.pipeline import rebase as MG

        ctx, gl = self._ctx({**MR, "merge_status": "need_rebase", "has_conflicts": True})
        ctx.dry_run = False
        wt = SimpleNamespace(path="/x", remote_sha="r")
        ctx.services.git = SimpleNamespace(
            prepared_checkout=lambda *a: wt,
            fetch_ref=lambda *a: "tsha",
            rebase_onto=lambda *a: (False, "lockfile не сливается построчно (перегенерировать): conan.lock"),
        )
        with unittest.mock.patch.object(MG, "merge_resolve", return_value=(True, "merge ok")) as mr_:
            self.assertEqual(FP_rebase.rebase_branch(ctx, gl.get_mr("g/p!1")), (True, "merge ok"))
        self.assertEqual(mr_.call_count, 1)

    def test_live_rebase_waits_and_reads_merge_error(self):
        from orchestrator.services.gitlab_api.live import GitlabLive

        states = iter(
            [
                {"sha": "a"},
                {"rebase_in_progress": True, "sha": "a"},
                {"rebase_in_progress": False, "sha": "a", "merge_error": "Rebase failed: conflicts"},
            ]
        )
        gl = GitlabLive.__new__(GitlabLive)
        gl.cli = SimpleNamespace(json=lambda m, p, body=None: None if m == "PUT" else next(states))
        gl.rebased, gl._cache = [], {}
        gl._invalidate = lambda *a, **k: None
        self.assertIn("Rebase failed", gl.rebase("g/p!1", poll=0))
        self.assertEqual(gl.rebased, [])

    def test_green_mr_plays_configured_manual_jobs_once(self):
        mr = {
            **MR,
            "behind": False,
            "manual": [{"id": 1, "name": "build"}, {"id": 2, "name": "cpp_publish"}, {"id": 3, "name": "deploy"}],
        }
        ctx, gl = self._ctx(mr)
        ctx.dry_run = False
        self.assertEqual(len(FP_queue.select_mrs(ctx, {})), 1)
        out = FP.fix_pipeline_one(ctx, gl.get_mr("g/p!1"))
        self.assertEqual(out["actions"], ["play"])
        self.assertEqual(gl.played, [("g/p!1", 1), ("g/p!1", 2)])
        self.assertEqual(FP_queue.select_mrs(ctx, {}), [])  # нажато — не берём, пока head тот же
        with self.assertRaises(SkipItem):
            FP.fix_pipeline_one(ctx, gl.get_mr("g/p!1"))

    def test_other_project_plays_only_wildcard(self):
        mr = {**MR, "id": "g/q!1", "project": "g/q", "behind": False, "manual": [{"id": 1, "name": "build"}]}
        ctx, gl = self._ctx(mr)
        self.assertEqual(FP_queue.select_mrs(ctx, {}), [])

    def test_settings_yaml_play_manual_parses(self):
        """settings.yaml читает свой парсер (без [..] и кавычек) — правила должны дойти списками."""
        path = os.path.join(os.path.dirname(__file__), "..", "config", "settings.yaml")
        rules = load_settings(open(path).read()).get("fix_pipeline.play_manual")
        self.assertEqual(rules["adas/mw/adcu/adcu_soc_sw"], ["build eng TDA4 SOC"])
        self.assertEqual(rules["adas/*"], ["cpp_publish"])

    def test_lock_check_failed_plays_lock_update_once(self):
        mr = {
            **MR,
            "behind": False,
            "sha": "abc123",
            "ci": {"status": "failed", "failed": ["conan-lock-check"], "kind": "lint"},
            "manual": [{"id": 9, "name": "conan-lock-update"}, {"id": 8, "name": "build eng TDA4 SOC"}],
        }
        ctx, gl = self._ctx(mr)
        ctx.dry_run = False
        self.assertEqual(len(FP_queue.select_mrs(ctx, {})), 1)
        out = FP.fix_pipeline_one(ctx, gl.get_mr("g/p!1"))
        self.assertEqual(out["actions"], ["lock-update"])
        self.assertEqual(gl.played, [("g/p!1", 9)])
        self.assertIn("нажал «conan-lock-update»", ctx.reports[0])
        with self.assertRaises(SkipItem):  # на том же head второй раз не жмём
            FP.fix_pipeline_one(ctx, gl.get_mr("g/p!1"))

    def test_style_failed_plays_style_apply_once(self):
        """08.12 adcu!3047: code-style красный, clang-format в pre-commit репы нет — жмём code-style-apply (CI сам
        форматирует и коммитит)."""
        mr = {
            **MR,
            "behind": False,
            "sha": "abc123",
            "ci": {"status": "failed", "failed": ["code-style"], "kind": "lint"},
            "manual": [{"id": 7, "name": "code-style-apply"}, {"id": 9, "name": "conan-lock-update"}],
        }
        ctx, gl = self._ctx(mr)
        ctx.dry_run = False
        out = FP.fix_pipeline_one(ctx, gl.get_mr("g/p!1"))
        self.assertEqual(out["actions"], ["style-apply"])
        self.assertEqual(gl.played, [("g/p!1", 7)])
        with self.assertRaises(SkipItem):  # на том же head второй раз не жмём
            FP.fix_pipeline_one(ctx, gl.get_mr("g/p!1"))

    def test_lock_check_failed_without_button_goes_to_human(self):
        mr = {**MR, "behind": False, "ci": {"status": "failed", "failed": ["conan-lock-check"], "kind": "lint"}}
        ctx, gl = self._ctx(mr)
        ctx.dry_run = False
        with self.assertRaises(SkipItem):
            FP.fix_pipeline_one(ctx, gl.get_mr("g/p!1"))
        self.assertTrue(any("❗" in r for r in ctx.reports))


if __name__ == "__main__":
    unittest.main()
