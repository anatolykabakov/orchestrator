"""Тонкий роутер движков (opencode / Claude Code), адаптер Claude Code, MCP git_read."""

import json
import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents.shared import session as taskctx
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.core.services.engines.claude_code import ClaudeCodeService, _linked_dirs, _project_dir
from orchestrator.core.services.engines.base import EngineBase


class Eng(EngineBase):
    def __init__(self, name, known=()):
        self.name, self.known = name, set(known)

    def session_exists(self, sid, cwd):
        return sid in self.known

    def dump_session(self, *a):
        return ""



class TestLinkedDirs(unittest.TestCase):
    """--add-dir для каталогов-симлинков наружу (чекауты .orc на другом разделе) — иначе Claude не пишет в них."""

    def test_orc_symlink_outside_cwd(self):
        ws, data = tempfile.mkdtemp(), tempfile.mkdtemp()
        os.makedirs(os.path.join(data, "orc", "repo"))
        os.symlink(os.path.join(data, "orc"), os.path.join(ws, ".orc"))
        os.makedirs(os.path.join(ws, "plain"))
        self.assertEqual(_linked_dirs(ws), [os.path.realpath(os.path.join(data, "orc"))])

    def test_symlink_inside_cwd_and_files_ignored(self):
        ws = tempfile.mkdtemp()
        os.makedirs(os.path.join(ws, "real"))
        os.symlink(os.path.join(ws, "real"), os.path.join(ws, "alias"))
        open(os.path.join(ws, "f"), "w").close()
        os.symlink(os.path.join(ws, "f"), os.path.join(ws, "flink"))
        self.assertEqual(_linked_dirs(ws), [])

class TestRouter(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="eng_")
        self.ledger = Ledger(os.path.join(tmp, "l.sqlite3"))
        self.oc, self.cc = Eng("opencode", {"ses_1"}), Eng("claude", {"uuid-1"})
        self.tmp = tmp

    def ctx(self):
        services = SimpleNamespace(engine=self.oc)
        st = Settings({"workspace": self.tmp})
        return Context(st, services, self.ledger, Logger(quiet=True), dry_run=False)

    def test_sessions_do_not_mix_between_engines(self):
        ctx = self.ctx()
        key = "opencode.session.ADAS-1"
        taskctx.save_session(ctx, key, "uuid-1", "t", self.cc)
        self.assertEqual(self.ledger.get_state("claude.session.ADAS-1"), "uuid-1")
        self.assertIsNone(self.ledger.get_state(key))  # сессия opencode не тронута
        self.assertEqual(taskctx.task_session(ctx, key, self.cc), "uuid-1")
        self.assertEqual(taskctx.task_session(ctx, key, self.oc), "")  # у opencode своей нет

    def test_resume_note_only_for_opencode(self):
        self.assertEqual(taskctx.resumed(self.oc, "ses_1"), "ses_1")
        self.assertEqual(taskctx.resumed(self.cc, "uuid-1"), "")


class TestClaudeAdapter(unittest.TestCase):
    def _run(self, stdout, **kw):
        cc = ClaudeCodeService(model="claude-sonnet-5-5")
        done = subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")
        with mock.patch("subprocess.run", return_value=done) as run:
            out = cc.run("промпт", cwd="/tmp", **kw)
        return out, run.call_args

    def test_parses_stream_and_builds_command(self):
        stream = "\n".join(
            json.dumps(e)
            for e in [
                {"type": "system", "session_id": "s-1"},
                {"type": "assistant", "session_id": "s-1"},
                {"type": "result", "session_id": "s-1", "result": 'готово {"ok": true}'},
            ]
        )
        (final, sid), call = self._run(stream, agent="orc-dev", resume="0b6c1f2e-3a4d-4e5f-8a9b-0c1d2e3f4a5b", fork=True)
        self.assertEqual((final, sid), ('готово {"ok": true}', "s-1"))
        cmd = call.args[0]
        self.assertEqual(call.kwargs["input"], "промпт")  # промпт — через stdin
        self.assertIn("--strict-mcp-config", cmd)
        self.assertEqual(cmd[cmd.index("--setting-sources") + 1], "project")
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "acceptEdits")
        self.assertIn("Edit", cmd)
        self.assertEqual(cmd[cmd.index("--resume") + 1], "0b6c1f2e-3a4d-4e5f-8a9b-0c1d2e3f4a5b")
        self.assertIn("--fork-session", cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], "claude-sonnet-5-5")

    def test_opencode_session_not_resumed(self):
        """09.12: сессия из ledger, начатая при engine: opencode (ses_…), — claude --resume её отвергал (rc=1),
        ход пропадал; теперь — новая сессия."""
        _, call = self._run('{"type": "result", "session_id": "s-1", "result": "ok"}', resume="ses_db310aa9affe8Ja0vy9W5Uo52v")
        self.assertNotIn("--resume", call.args[0])

    def test_reader_cannot_edit(self):
        _, call = self._run("", agent="orc-reader")
        cmd = call.args[0]
        dis = cmd[cmd.index("--disallowedTools") + 1 : cmd.index("--permission-mode")]
        self.assertIn("Edit", dis)
        self.assertIn("Write", dis)
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "default")

    def test_session_file_location(self):
        # несуществующий путь: realpath его не разворачивает (на хосте /workspace — ссылка на home, 26.11)
        self.assertTrue(str(_project_dir("/nonexistent-orc/atom")).endswith(".claude/projects/-nonexistent-orc-atom"))


class TestGitRead(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="ws_")
        repo = os.path.join(self.ws, "r")
        os.makedirs(repo)
        subprocess.run(["git", "init", "-q", repo], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                repo,
                "-c",
                "user.email=t@t",
                "-c",
                "user.name=t",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "first",
            ],
            check=True,
        )

    def _call(self, repo, args):
        from orchestrator.core.mcp import gitlab as m

        with mock.patch.dict(os.environ, {"ORC_WORKSPACE": self.ws}):
            return m._git_read({"repo": repo, "args": args})

    def test_read_ok(self):
        self.assertIn("first", self._call("r", "log --oneline"))

    def test_write_and_escape_rejected(self):
        self.assertTrue(self._call("r", "push origin x").startswith("ERROR"))
        self.assertTrue(self._call("r", "log --output=/tmp/x").startswith("ERROR"))
        self.assertTrue(self._call("r", "branch -D master").startswith("ERROR"))
        self.assertTrue(self._call("..", "log").startswith("ERROR"))

    def test_exec_and_outside_reads_rejected(self):
        """26.11 (ревью): grep -O запускал команду, diff --no-index и blame --contents читали токены, branch -f
        двигал ветки."""
        mark = os.path.join(self.ws, "pwned")
        for args in (
            f"grep -O'touch {mark}' first",
            f"grep -nO'touch {mark}' first",
            "grep --open-files-in-pager=sh first",
            "diff --no-index /dev/null /etc/hostname",
            "grep --no-index x /etc",
            "blame --contents /etc/hostname x",
            "branch -f other HEAD",
            "branch newb",
            "branch -c master x",
        ):
            self.assertTrue(self._call("r", args).startswith("ERROR"), args)
        self.assertFalse(os.path.exists(mark))
        self.assertNotIn("ERROR", self._call("r", "branch -a --list 'ma*'"))
        self.assertNotIn("ERROR", self._call("r", "branch --contains HEAD"))


class TestOpencodeFailure(unittest.TestCase):
    def test_stderr_is_not_an_answer(self):
        from types import SimpleNamespace
        from unittest import mock
        from orchestrator.core.services.engines import opencode as O

        svc = O.OpencodeService.__new__(O.OpencodeService)
        svc.log, svc.timeout = None, 10
        svc._model = lambda m=None: "m"
        bad = SimpleNamespace(returncode=1, stdout="", stderr="Error: provider 400 /home/x/secret/path")
        with mock.patch.object(O.subprocess, "run", return_value=bad):
            self.assertEqual(O.OpencodeService.run(svc, "p", cwd="/tmp"), ("", ""))


class TestJsonNotLast(unittest.TestCase):
    def test_earlier_json_is_recovered(self):
        import json as _j
        from types import SimpleNamespace
        from unittest import mock
        from orchestrator.core.services.engines import opencode as O

        lines = [
            _j.dumps({"type": "text", "part": {"text": 'Итог:\n```json\n{"type": "analysis", "steps": []}\n```'}}),
            _j.dumps({"type": "text", "part": {"text": "Продолжаю сбор фактов."}}),
        ]
        svc = O.OpencodeService.__new__(O.OpencodeService)
        svc.log, svc.timeout = None, 10
        svc._model = lambda m=None: "m"
        with mock.patch.object(
            O.subprocess, "run", return_value=SimpleNamespace(returncode=1, stdout="\n".join(lines), stderr="400")
        ):
            data, _ = O.OpencodeService.run_json(svc, "p", cwd="/tmp")
        self.assertEqual(data, {"type": "analysis", "steps": []})


class TestSessionBackend(unittest.TestCase):
    def test_export_and_delete_use_daemon_server(self):
        """26.11: export/delete без --server шли в background service хоста со старой базой — сессии демона
        «не существовали», каждая задача стартовала холодно."""
        from orchestrator.core.services.engines import opencode as O
        from orchestrator.core.services.engines import opencode_server as S

        svc = O.OpencodeService.__new__(O.OpencodeService)
        svc.log, svc.server, svc.server_port = None, True, 49480
        calls = []

        def run(cmd, **kw):
            calls.append((cmd, kw.get("env", {})))
            if kw.get("stdout") is not None:
                kw["stdout"].write(b'{"messages": [1]}')
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        srv = {"url": "http://127.0.0.1:49480", "password": "pw"}
        with mock.patch.object(S, "ensure", return_value=srv), mock.patch.object(O.subprocess, "run", side_effect=run):
            self.assertTrue(svc.session_exists("ses_x", "/tmp"))
            svc.delete_session("ses_x", "/tmp")
        for cmd, env in calls:
            self.assertIn("--server", cmd)
            self.assertEqual(env.get("OPENCODE_PASSWORD"), "pw")
        svc.server = False
        calls.clear()
        with mock.patch.object(O.subprocess, "run", side_effect=run):
            svc.session_exists("ses_x", "/tmp")
        self.assertIn("--standalone", calls[0][0])


class TestServerResilience(unittest.TestCase):
    """27.11 (ревью): сервер не гасится по тексту инструментов, повтор не трогает self.server, чужой pid не убивается,
    перезапуск ждёт ходов во всех процессах."""

    def _svc(self):
        from orchestrator.core.services.engines import opencode as O

        svc = O.OpencodeService.__new__(O.OpencodeService)
        svc.log, svc.server, svc.server_port, svc.timeout = None, True, 49480, 60
        svc.model, svc.effort = "m", {}
        return svc

    def test_tool_output_does_not_mark_server_down(self):
        from orchestrator.core.services.engines import opencode as O
        from orchestrator.core.services.engines import opencode_server as S

        tool = json.dumps({"type": "tool_use", "part": {"state": {"output": "Unable to connect to remote atom"}}})
        srv = {"url": "http://127.0.0.1:49480", "password": "pw"}
        with (
            mock.patch.object(S, "ensure", return_value=srv),
            mock.patch.object(S, "mark_bad") as bad,
            mock.patch.object(O.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=tool, stderr="")),
        ):
            self._svc().run("p", cwd="/tmp")
        bad.assert_not_called()

    def test_retry_standalone_keeps_shared_flag(self):
        from orchestrator.core.services.engines import opencode as O
        from orchestrator.core.services.engines import opencode_server as S

        svc, cmds = self._svc(), []

        def run(cmd, **kw):
            cmds.append(cmd)
            if "--server" in cmd:
                return SimpleNamespace(returncode=1, stdout="", stderr="ECONNREFUSED 127.0.0.1:49480")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        srv = {"url": "http://127.0.0.1:49480", "password": "pw"}
        with (
            mock.patch.object(S, "ensure", return_value=srv),
            mock.patch.object(S, "mark_bad") as bad,
            mock.patch.object(O.subprocess, "run", side_effect=run),
        ):
            svc.run("p", cwd="/tmp")
        bad.assert_called_once()
        self.assertEqual(bad.call_args[0][0], srv)
        self.assertIn("--standalone", cmds[1])
        self.assertTrue(svc.server)  # общий флаг не тронут

    def test_mark_bad_spares_other_server_and_foreign_pid(self):
        from orchestrator.core.services.engines import opencode_server as S

        d = tempfile.mkdtemp()
        state = os.path.join(d, "state.json")
        with open(state, "w") as f:
            json.dump({"pid": os.getpid(), "port": 49480, "password": "new"}, f)
        with (
            mock.patch.object(S, "_STATE", state),
            mock.patch.object(S.os, "killpg") as kp,
            mock.patch.object(S, "_responds", return_value=False),
        ):
            S.mark_bad({"password": "old"})  # уже другой сервер — не трогаем
            self.assertTrue(os.path.exists(state))
            S.mark_bad({"password": "new"})  # наш, но pid — не opencode serve (этот тест) — не убиваем
        kp.assert_not_called()
        self.assertFalse(os.path.exists(state))

    def test_mark_bad_spares_server_that_still_answers(self):
        """Аудит 28.11: разовый «socket hang up» — сервер жив, его не гасим (killpg убивал ходы второго слота)."""
        from orchestrator.core.services.engines import opencode_server as S

        d = tempfile.mkdtemp()
        state = os.path.join(d, "state.json")
        with open(state, "w") as f:
            json.dump({"pid": os.getpid(), "port": 49480, "password": "new"}, f)
        with (
            mock.patch.object(S, "_STATE", state),
            mock.patch.object(S, "_stop") as stop,
            mock.patch.object(S, "_responds", return_value=True),
        ):
            S.mark_bad({"password": "new"})
        stop.assert_not_called()
        self.assertTrue(os.path.exists(state))

    def test_active_turn_blocks_restart(self):
        from orchestrator.core.services.engines import opencode_server as S

        d = tempfile.mkdtemp()
        with mock.patch.object(S, "_TURNS", os.path.join(d, "turns")):
            self.assertTrue(S._idle())
            with S.active():
                self.assertFalse(S._idle())
            self.assertTrue(S._idle())


if __name__ == "__main__":
    unittest.main()


class TestReviewEngineFixes(unittest.TestCase):
    """Ревью 26.11: п.3 (JSON прошлого хода после таймаута), п.4 (``` с кодом), п.11 (итог сейчас), п.63 (wait)."""

    def test_json_with_code_blocks(self):
        from orchestrator.core.services.engines.opencode import _extract_json

        whole = '{"items":[{"n":1,"verdict":"answer","reply":"Так: ```cpp\nfoo();\n``` готово"}]}'
        self.assertEqual(_extract_json(whole)["items"][0]["n"], 1)
        mixed = 'Смотрю ```cpp\nint x{1};\n``` и итог:\n```json\n{"items": [{"n": 2}]}\n```'
        self.assertEqual(_extract_json(mixed), {"items": [{"n": 2}]})
        prefixed = 'Итог: {"items": [{"n": 3, "reply": "```py\nx\n```"}]}'
        self.assertEqual(_extract_json(prefixed)["items"][0]["n"], 3)
        # 08.12 триаж tsr!82: кавычки внутри значения без экранирования — итог не терять
        stray = 'Итог:\n```json\n{"items": [{"n": 1, "task": "комментарий «Must come after "lmb"» над блоком"}]}\n```'
        self.assertEqual(_extract_json(stray)["items"][0]["task"], 'комментарий «Must come after "lmb"» над блоком')

    def test_timeout_does_not_reuse_previous_turn(self):
        from orchestrator.core.services.engines import opencode as O

        svc = O.OpencodeService.__new__(O.OpencodeService)
        svc.log, svc.timeout, svc.server = None, 10, False
        svc._model = lambda m=None: "m"
        ok = SimpleNamespace(
            returncode=0,
            stderr="",
            stdout=json.dumps(
                {"type": "text", "sessionID": "ses_a", "part": {"text": '{"items": [{"n": 1, "mr": "A"}]}'}}
            ),
        )
        with mock.patch.object(O.subprocess, "run", return_value=ok), mock.patch.object(O, "record_turn"):
            self.assertEqual(svc.run_json("p", cwd="/tmp")[0]["items"][0]["mr"], "A")
        boom = subprocess.TimeoutExpired("opencode", 10, output=json.dumps({"type": "step", "sessionID": "ses_b"}))
        with mock.patch.object(O.subprocess, "run", side_effect=boom), mock.patch.object(O, "record_turn") as rec:
            data, sid = svc.run_json("p", cwd="/tmp")
        self.assertEqual(data, {})
        self.assertEqual(sid, "ses_b")  # сессия есть — можно попросить итог по собранному
        self.assertEqual(rec.call_args.kwargs.get("rc"), "timeout")
        self.assertIn("wait", rec.call_args.kwargs)

    def test_timeout_before_first_event_interrupts_resumed_session(self):
        """Аудит 28.11: таймаут до первого JSON-события — id в выводе нет; продолжали ses_r — его и прерываем."""
        from orchestrator.core.services.engines import opencode as O

        svc = O.OpencodeService.__new__(O.OpencodeService)
        svc.log, svc.timeout, svc.server = None, 10, False
        svc._model = lambda m=None: "m"
        srv = {"url": "http://127.0.0.1:1", "password": "p"}
        boom = subprocess.TimeoutExpired("opencode", 10, output="")
        with (
            mock.patch.object(O.subprocess, "run", side_effect=boom),
            mock.patch.object(O, "record_turn"),
            mock.patch.object(svc, "_backend", return_value=(srv, ["--server", srv["url"]], {})),
            mock.patch(
                "orchestrator.core.services.engines.opencode_server.active",
                return_value=__import__("contextlib").nullcontext(),
            ),
            mock.patch("orchestrator.core.services.engines.opencode_server.interrupt", return_value=True) as intr,
        ):
            _, sid = svc.run("p", cwd="/tmp", resume="ses_r")
            self.assertEqual(sid, "ses_r")
            intr.assert_called_once()
            self.assertEqual(intr.call_args.args[3], "ses_r")
            intr.reset_mock()
            svc.run("p", cwd="/tmp", resume="ses_r", fork=True)  # форк — ход в другой сессии, родителя не трогаем
            intr.assert_not_called()

    def test_empty_answer_is_not_parsed(self):
        from orchestrator.agents.shared import land

        eng = SimpleNamespace(run_json=lambda *a, **k: ({}, "ses_x"))
        ctx = SimpleNamespace(
            dry_run=False, run_id="r", ledger=SimpleNamespace(path="/tmp/l.sqlite3"), settings=Settings({})
        )
        with mock.patch.object(land, "workspace", return_value="/tmp"):
            self.assertEqual(land.turn(ctx, eng, "p", "ses_x", "orc-dev", "t"), (None, "ses_x"))
