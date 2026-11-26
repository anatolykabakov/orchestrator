"""Модель MR на записанных (обезличенных) реальных MR: треды, голоса, my_threads, журнал решений.

Фикстуры — tests/fixtures/gitlab_*.json, запись — tests/fixtures/record_gitlab.py. Ожидаемые числа сняты
с живого GitLab в момент записи (12.11.2026): own_mr — navigation!254 (мой, правки ассистента),
own_reviewed — local_map_builder!151 (мой, авторевью), foreign_review — adas-spec!149 (чужой, я ревьюер).
"""

import json
import os
import unittest

from orchestrator.services.gitlab_api.live import GitlabLive

_FX = os.path.join(os.path.dirname(__file__), "fixtures")


class _Replay:
    def __init__(self, rec):
        self.rec = rec

    def json(self, method, path, body=None):
        assert method == "GET", path
        if "/discussions" in path:
            return self.rec["discussions"] if path.endswith("&page=1") else []
        return self.rec["mr"]


def _load(name):
    with open(os.path.join(_FX, f"gitlab_{name}.json"), encoding="utf-8") as f:
        rec = json.load(f)
    gl = GitlabLive.__new__(GitlabLive)
    gl.cli, gl.targets, gl._me, gl._disc = _Replay(rec), [], "me", {}
    gl._cache = {}
    return gl, gl._mr_dict("g/p!1")


class RecordedMrTest(unittest.TestCase):
    def test_counts_match_live(self):
        want = {"own_reviewed": (True, 6, 7, 0), "foreign_review": (False, 6, 16, 10)}
        for name, (mine, my_t, thr, log) in want.items():
            with self.subTest(name):
                _, mr = _load(name)
                self.assertEqual(
                    (mr["mine"], len(mr["my_threads"]), len(mr["threads"]), len(mr["resolved_log"])),
                    (mine, my_t, thr, log),
                )

    def test_voice_rules(self):
        for name in ("own_mr", "own_reviewed", "foreign_review"):
            with self.subTest(name):
                _, mr = _load(name)
                for t in mr["threads"]:  # треды других ассистентов (правки, чат, задача) — не в работу
                    self.assertTrue(not t["voice"].startswith("ai:") or t["voice"] == "ai:review", t["voice"])
                    if t["voice"] == "me":
                        self.assertTrue(mr["mine"])  # мои ручные треды в чужом MR — не правки
                        self.assertNotIn("@qwen", t["text"].lower())
                for t in mr["my_threads"]:  # сопровождение ревью: ассистент ревью / мои в чужом
                    first = t["notes"][0]["voice"]
                    self.assertTrue(first == "ai:review" or (first == "me" and not mr["mine"]), first)
                    self.assertEqual(t["last_voice"], t["notes"][-1]["voice"])

    def test_own_mr_fix_assistant_replies_are_last_voice(self):
        _, mr = _load("own_mr")
        self.assertTrue(mr["mine"])
        ai_last = [t for t in mr["threads"] if t["last_voice"] == "ai:fix_comments"]
        self.assertTrue(ai_last)  # ответы ассистента правок распознаны по подписи (и старой метке)
        for t in ai_last:
            self.assertNotEqual(t["voice"], "ai:fix_comments")

    def test_resolved_log_only_resolved_threads(self):
        _, mr = _load("foreign_review")
        resolved_ids = {t["id"] for t in mr["threads"] if t["resolved"]} | {
            t["id"] for t in mr["my_threads"] if t["resolved"]
        }
        for d in mr["resolved_log"]:
            self.assertTrue(d["ask"])
            self.assertNotIn("<!--", d["ask"] + d["outcome"])  # журнал — без служебных меток
        self.assertTrue(resolved_ids & {d["id"] for d in mr["resolved_log"]})


if __name__ == "__main__":
    unittest.main()


class BotThreadsTest(unittest.TestCase):
    def test_bot_report_is_not_a_review_thread(self):
        """navigation!403: отчёт GitLab-Security-Bot (policy violation) — не тред для правок и не решение."""
        with open(os.path.join(_FX, "gitlab_own_reviewed.json"), encoding="utf-8") as f:
            rec = json.load(f)
        rec["discussions"].append(
            {
                "id": "dbot",
                "individual_note": True,
                "notes": [
                    {
                        "id": 9001,
                        "system": False,
                        "resolvable": False,
                        "resolved": False,
                        "position": None,
                        "author": {"username": "GitLab-Security-Bot"},
                        "body": "<!-- policy_violation_comment -->\nthis merge request has policy violations",
                    }
                ],
            }
        )
        gl = GitlabLive.__new__(GitlabLive)
        gl.cli, gl.targets, gl._me, gl._disc, gl._cache = _Replay(rec), [], "me", {}, {}
        mr = gl._mr_dict("g/p!1")
        self.assertNotIn("dbot", {t["id"] for t in mr["threads"]})
        self.assertEqual(len(mr["threads"]), 7)


class _TagCli:
    """Пайплайн тега sfs 0.0.13 (13.11): публикаций три, успешна только publish_only_src."""

    UPLOAD = (
        "sensors_functions_status/0.0.13@atom/stable: Uploading recipe "
        "'sensors_functions_status/0.0.13@atom/stable#328495f9a7875fba39b913f187f5d45cdd2041cf' (31.1KB)\n"
        "Upload completed in 1s\n"
    )

    def __init__(self, jobs):
        self.jobs = jobs

    def json(self, method, path, body=None):
        if "/pipelines?ref=" in path:
            return [{"id": 1}]
        return self.jobs

    def raw(self, method, path):
        return self.UPLOAD if "/jobs/3/" in path else ""


class TagPublishedTest(unittest.TestCase):
    def _gl(self, jobs):
        gl = GitlabLive.__new__(GitlabLive)
        gl.cli, gl.targets, gl._me, gl._disc, gl._cache = _TagCli(jobs), [], "me", {}, {}
        return gl

    def test_any_publish_job_counts_one_success_is_enough(self):
        """sfs: имена не publish/cpp_publish, arm8/asan упали — пакет всё равно есть (было «не опубликован»)."""
        gl = self._gl(
            [
                {"id": 1, "name": "publish_arm8", "status": "failed"},
                {"id": 2, "name": "publish_asan", "status": "failed"},
                {"id": 3, "name": "publish_only_src", "status": "success"},
            ]
        )
        got = gl.tag_published("g/sfs", "0.0.13", ["publish", "cpp_publish"])
        self.assertEqual((got["status"], got["refs"]), ("success", ["sensors_functions_status/0.0.13@atom/stable"]))

    def test_all_publish_failed_is_failed(self):
        gl = self._gl(
            [
                {"id": 1, "name": "publish_arm8", "status": "failed"},
                {"id": 2, "name": "cpp_publish", "status": "canceled"},
            ]
        )
        self.assertEqual(gl.tag_published("g/x", "1.0.0", ["cpp_publish"])["status"], "failed")


class _TwoPipelinesCli(_TagCli):
    """navigation v0.15.0: push-пайплайн опубликовал, ручной (новее) — отменён."""

    def json(self, method, path, body=None):
        if "/pipelines?ref=" in path:
            return [{"id": 2}, {"id": 1}]  # новый первым
        if "/pipelines/2/jobs" in path:
            return [{"id": 9, "name": "cpp_publish", "status": "canceled"}]
        return [{"id": 3, "name": "cpp_publish", "status": "success"}]


class TagPublishedPipelinesTest(unittest.TestCase):
    def test_any_pipeline_of_tag_counts(self):
        gl = GitlabLive.__new__(GitlabLive)
        gl.cli, gl.targets, gl._me, gl._disc, gl._cache = _TwoPipelinesCli([]), [], "me", {}, {}
        self.assertEqual(gl.tag_published("g/nav", "v0.15.0", ["cpp_publish"])["status"], "success")
