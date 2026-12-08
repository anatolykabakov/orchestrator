"""gitlab_comments: один ход orc-dev → правка/ответ/человеку/пропуск, описание MR, честные «Поправил»."""

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.tests._stubs import services as stub_services
from orchestrator.agents.inbox.gitlab.one import gitlab_comments_one
from orchestrator.agents.inbox.gitlab.triage import norm, render_threads
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.services import FakeGitlab
from orchestrator.services.engines.base import EngineBase

DESC = "Шаг 2 контракта. Сделано: convert.cpp заполняет поле horizon_segment. " * 3

TRIAGE = {
    "items": [
        {
            "n": 1,
            "verdict": "fix",
            "task": "публиковать сегмент только на кадрах с замером",
            "deferred": "перенос в позу — дизайн",
        },
        {"n": 2, "verdict": "human"},
        {
            "n": 3,
            "verdict": "answer",
            "reply": "Верно, convert.cpp пишет только line (convert.cpp:334). Описание MR неверно — правится.",
            "desc": "убрать «convert.cpp заполняет поле»",
        },
    ]
}
FIX = {"addressed": [{"n": 1, "summary": "сегмент только на кадрах с замером (lane_tracking.cpp:1531)"}], "skipped": []}


class DevOpencode(EngineBase):
    def __init__(self, triage=TRIAGE, fix=FIX, description=DESC.replace("convert.cpp заполняет", "позже заполнит")):
        self.triage, self.fix, self.description, self.runs = triage, fix, description, []

    def run(self, prompt, *, cwd, agent=None, resume="", **_):
        self.runs.append({"prompt": prompt, "agent": agent, "resume": resume})
        return f"=== description ===\n{self.description}\n=== end ===", resume or "ses_t"

    def run_json(self, prompt, *, cwd, agent=None, resume="", **_):
        self.runs.append({"prompt": prompt, "agent": agent, "resume": resume})
        data = self.fix if "Внеси правки" in prompt else self.triage  # триаж и правка — оба orc-dev (одна роль)
        return data, resume or "ses_new"

    def session_exists(self, sid, cwd):
        return sid == "ses_t"

    def dump_session(self, *a):
        return ""


class FakeGit:
    """Чекаут ветки MR: dirty — модель что-то правила."""

    def __init__(self, path, dirty=True):
        self.path, self._dirty, self.calls, self.pushed = path, dirty, [], False

    def prepared_checkout(self, project, branch):
        return SimpleNamespace(path=self.path, project=project, remote_sha="abc")

    def dirty(self, path):
        return self._dirty

    def _git(self, path, *args, **_):
        self.calls.append(args)
        return SimpleNamespace(stdout="+patch\n" if args[:1] == ("diff",) else "")

    def commit_all(self, wt, msg):
        return ["a.cpp"]

    def push_with_lease(self, wt, branch):
        self.pushed = True
        return True

    def rev_parse(self, path, ref):
        return "1234567890abcdef"

    def fetch_ref(self, wt, branch):  # target не зафетчился — правим без rebase
        return ""


def _mr():
    return {
        "id": "g/lmb!150",
        "project": "g/lmb",
        "branch": "fix/ADAS-1",
        "mine": True,
        "title": "Draft: ADAS-1",
        "description": DESC,
        "sha": "s1",
        "threads": [
            {
                "id": "t1",
                "text": "старая линия уезжает",
                "last_author": "nik",
                "path": "a.cpp",
                "line": 10,
                "author": "nik",
                "replies": [{"author": "me", "text": "смотрю"}, {"author": "nik", "text": "ок?"}],
            },
            {"id": "t2", "text": "не согласен с дизайном", "last_author": "dan", "path": ""},
            {"id": "t3", "text": "convert.cpp нет в диффе", "last_author": "nik", "path": ""},
        ],
    }


class TestParse(unittest.TestCase):
    def test_extract_json_skips_braces_in_reasoning(self):
        """ldw!29: рассуждение с `x{true}` и `{}` перед JSON — вердикт не должен теряться (→ human)."""
        from orchestrator.services.engines.opencode import _extract_json

        d = _extract_json(
            "поле `bool flag{true}` → `std::optional<bool> flag{}`; см. {см. node.h}\n\n"
            '{"items": [{"n": 1, "verdict": "fix", "task": "flag{true} → optional"}]}'
        )
        self.assertEqual(d["items"][0]["verdict"], "fix")

    def test_extract_json_tolerates_missing_last_brace(self):
        from orchestrator.services.engines.opencode import _extract_json

        d = _extract_json('итог:\n{"items": [{"n": 1, "verdict": "fix", "task": "a {b}"}]')
        self.assertEqual(d["items"][0]["task"], "a {b}")

    def test_extract_json_wrong_closing_bracket(self):
        """rc!1, 26.11: массив закрыт `}` — брался вложенный пункт без items, вердикт fix уходил человеку."""
        from orchestrator.services.engines.opencode import _extract_json

        d = _extract_json(
            'Тред ясен.\n{"items": [{"n": 1, "verdict": "fix", "task": "conan build conan -o \\"&:x=True\\" {a}"}}}'
        )
        self.assertEqual(d["items"][0]["verdict"], "fix")
        self.assertIn("{a}", d["items"][0]["task"])  # скобки внутри строк не трогаются

    def test_extract_json_raw_newlines_in_string(self):
        """Тикет из треда MM: модель пишет переносы строк прямо внутри строки description."""
        from orchestrator.services.engines.opencode import _extract_json

        raw = '{"summary": "Доки appware", "description": "Контекст:' + chr(10) + "h3. Шаги" + chr(10) + '* раз"}'
        d = _extract_json(raw)
        self.assertEqual(d["summary"], "Доки appware")
        self.assertIn("h3. Шаги", d["description"])

    def test_drop_desc_mentions(self):
        from orchestrator.agents.inbox.gitlab.describe import drop_desc_mentions

        self.assertEqual(
            drop_desc_mentions("Верно: line (a.cpp:1). Описание привожу в соответствие."),
            "Верно: line (a.cpp:1).",
        )

    def test_norm_human_keeps_model_reason(self):
        """07.12 tsr!82: причина вердикта human — в поле human; терялась, владелец получал «решать тебе»."""
        v = norm({"verdict": "human", "human": "противоречит тикету ADAS-1"})
        self.assertEqual((v.verdict, v.why), ("human", "противоречит тикету ADAS-1"))

    def test_norm_fixes_is_shared_word_for_other_mrs(self):
        """Словарь триажа общий с чатом: «fixes» — правки в других моих MR; «elsewhere» — из кэша вердиктов."""
        one = [{"mr": "g/lmb!182", "task": "поднять пин"}]
        for word, field in (("fixes", "fixes"), ("elsewhere", "elsewhere")):
            v = norm({"verdict": word, field: one})
            self.assertEqual((v.verdict, v.elsewhere), ("elsewhere", one))
        self.assertEqual(norm({"verdict": "fix", "task": "x", "fixes": one}).elsewhere, one)

    def test_norm_drops_nothing_deferred(self):
        self.assertEqual(norm({"verdict": "fix", "task": "x", "deferred": "Ничего — закрывает"}).deferred, "")
        self.assertEqual(norm({"verdict": "fix", "task": "x", "deferred": "склейка у DA"}).deferred, "склейка у DA")

    def test_desc_resent_as_diff_when_bot_edits_it(self):
        """26.11 (52774): бот правит описание после фикса — в следующий ход уходит только изменение."""
        from orchestrator.agents.inbox.gitlab.describe import desc_for_triage, desc_sent

        led = Ledger(os.path.join(tempfile.mkdtemp(), "l.db"))
        ctx = SimpleNamespace(ledger=led, dry_run=False)
        base = "\n".join(f"- пункт {i}: " + "текст " * 10 for i in range(40))
        first = desc_for_triage(ctx, {"description": base}, "ses_1")
        self.assertIn("пункт 39", first)
        self.assertIn("пункт 39", desc_for_triage(ctx, {"description": base}, "ses_1"))  # ход не прошёл — снова целиком
        desc_sent(ctx, "ses_1", "ses_1")  # ход прошёл — описание в сессии
        self.assertIn("не менялось", desc_for_triage(ctx, {"description": base}, "ses_1"))
        changed = desc_for_triage(ctx, {"description": base + "\n- новый пункт: срез по дуге"}, "ses_1")
        self.assertIn("изменения", changed)
        self.assertIn("+- новый пункт: срез по дуге", changed)
        self.assertNotIn("пункт 5:", changed)
        desc_sent(ctx, "ses_1", "ses_1")
        other = desc_for_triage(ctx, {"description": "совсем другое"}, "ses_1")  # переписано целиком — текстом
        self.assertEqual(other, "совсем другое")

    def test_norm_submodule_pointer_move_goes_to_human(self):
        """26.11 ADAS-55323 ход 6: перевод gitlink ушёл модели — правкой кода он не делается."""
        t = (
            "Перевести сабмодуль depend/atom_addon с head ветки b63b2e129 на коммит master аддона 899b0252 "
            "(merge-коммит !341, проверен: правило GNSSInfo есть на master/config.atom_app.cfg:57). Больше ничего не меняется."
        )
        v = norm({"verdict": "fix", "task": t})
        self.assertEqual(v.verdict, "human")
        self.assertIn("depend/atom_addon → 899b0252", v.why)
        # правка кода рядом со сдвигом сабмодуля — обычная правка
        mixed = "Поднять сабмодуль depend/atom_addon до 899b0252 и поправить src/node.cpp под новое правило"
        self.assertEqual(norm({"verdict": "fix", "task": mixed}).verdict, "fix")
        self.assertEqual(norm({"verdict": "fix", "task": "Обновить комментарий про сабмодуль в README"}).verdict, "fix")

    def test_norm(self):
        self.assertEqual(norm({"verdict": "fix", "task": "x"}).verdict, "fix")
        self.assertEqual(norm({"verdict": "fix", "task": ""}).verdict, "human")
        self.assertEqual(norm({"verdict": "answer", "reply": ""}).verdict, "human")
        self.assertEqual(norm({"verdict": "мусор"}).verdict, "human")

    def test_render_has_replies(self):
        r = render_threads(_mr()["threads"])
        self.assertIn("#1 [a.cpp:10] nik: старая линия уезжает", r)
        self.assertIn("↳ nik: ок?", r)
        self.assertIn("#2 [общий]", r)


class TestFlow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fc_")
        os.makedirs(os.path.join(self.tmp, "var", "traces"))
        self.ledger = Ledger(os.path.join(self.tmp, "var", "ledger.sqlite3"))
        self.ledger.set_state("opencode.session.ADAS-1", "ses_t")
        self.settings = Settings({"workspace": self.tmp, "builds": {"g/lmb": "true"}})

    def _run(self, oc, git=None, dry=False):
        gl = FakeGitlab([_mr()])
        gl.me = lambda: "me"
        services = stub_services(engine=oc, gitlab=gl, git=git)
        ctx = Context(self.settings, services, self.ledger, Logger(quiet=True), dry_run=dry)
        with mock.patch("orchestrator.agents.work.land_check", return_value=""):
            return gitlab_comments_one(ctx, gl.mrs[0]), gl

    def test_red_build_gets_one_repair_turn(self):
        # 20.11 LMB!182: «no member SteadyNow» — откат без попытки поднять appware. Теперь кодер чинит в той же сессии
        git = FakeGit(os.path.join(self.tmp, "lmb"))

        class RepairOc(DevOpencode):
            def run_json(self, prompt, **kw):
                if "Сборка после твоей правки" in prompt:
                    self.runs.append({"prompt": prompt, "agent": kw.get("agent"), "resume": kw.get("resume", "")})
                    return {"done": "appware 2.3.0 → 2.7.0 в conanfile"}, "ses_t"
                return super().run_json(prompt, **kw)

        oc = RepairOc()
        checks = iter(["сборка красная — ошибка компиляции: no member SteadyNow", ""])
        with mock.patch("orchestrator.agents.work.land_check", side_effect=lambda *a, **k: next(checks)):
            gl = FakeGitlab([_mr()])
            gl.me = lambda: "me"
            ctx = Context(
                self.settings,
                stub_services(engine=oc, gitlab=gl, git=git),
                self.ledger,
                Logger(quiet=True),
                dry_run=False,
            )
            gitlab_comments_one(ctx, gl.mrs[0])
        repair = [r for r in oc.runs if "Сборка после твоей правки" in r["prompt"]]
        self.assertEqual(len(repair), 1)
        self.assertIn("no member SteadyNow", repair[0]["prompt"])
        self.assertTrue(git.pushed)

    def test_no_verify_no_coder_turn(self):
        """Ревью 26.11 п.61: без verify правка откатывается при посадке — кодер не ходит, тред человеку с причиной."""
        self.settings = Settings({"workspace": self.tmp})
        oc = DevOpencode()
        self._run(oc, git=FakeGit(os.path.join(self.tmp, "lmb")))
        self.assertFalse([r for r in oc.runs if "Внеси правки" in r["prompt"]])

    def test_manual_hold_without_thread_stays(self):
        from orchestrator.agents.inbox import hold
        from orchestrator.core.context import Context, Logger

        ctx = Context(self.settings, stub_services(), self.ledger, Logger(quiet=True), dry_run=False)
        hold.put_manual(ctx, "g/x!1", "план Б")
        self.assertEqual(hold.active(ctx, {"id": "g/x!1"})["why"], "план Б")
        hold.clear(ctx, "g/x!1")
        self.assertEqual(hold.active(ctx, {"id": "g/x!1"}), {})

    def test_thread_gets_code_around_its_line(self):
        from orchestrator.agents.inbox.gitlab.triage import render_threads

        root = os.path.join(self.tmp, "clone")
        os.makedirs(root)
        with open(os.path.join(root, "a.cpp"), "w") as f:
            f.write("\n".join(f"line{i}" for i in range(1, 41)))
        out = render_threads([{"path": "a.cpp", "line": 20, "text": "тут баг", "author": "nik"}], root)
        self.assertIn("код в ветке MR сейчас (a.cpp)", out)
        self.assertIn("20> line20", out)
        self.assertIn("8: line8", out)
        self.assertNotIn("7: line7", out)

    def test_hold_pauses_whole_mr(self):
        # appware!375: «не стоит чинить ничего пока» — правки по другим тредам не делать, MR на паузе
        tri = {
            "items": [{"n": 1, "verdict": "fix", "task": "x"}, {"n": 2, "verdict": "hold", "reply": "не чинить пока"}]
        }
        git = FakeGit(os.path.join(self.tmp, "lmb"))
        oc = DevOpencode(triage=tri)
        out, gl = self._run(oc, git)
        self.assertFalse(git.pushed)
        self.assertEqual(len(oc.runs), 1)  # только триаж, кодера нет
        self.assertEqual(gl.replies, [])
        self.assertIn("не чинить пока", self.ledger.get_state("mr.hold.g/lmb!150"))
        from orchestrator.core.errors import SkipItem

        with self.assertRaises(SkipItem):  # следующий прогон — пропуск без триажа
            self._run(DevOpencode(triage=tri), git)

    def test_elsewhere_queues_fix_in_my_other_mr(self):
        # navigation!418: ревью в одном MR, правка — в моём lmb!182; ревьюер и пин на релиз — мне
        tri = {
            "items": [
                {"n": 1, "verdict": "ignore"},
                {
                    "n": 2,
                    "verdict": "elsewhere",
                    "elsewhere": [
                        {"mr": "lmb!182", "task": "детектор — на часы AppWare"},
                        {"mr": "x!9", "task": "что-то в чужом"},
                    ],
                    "human": "добавить Ивана в ревьюеры",
                },
                {"n": 3, "verdict": "ignore"},
            ]
        }
        other = {"id": "g/lmb!182", "project": "g/lmb", "branch": "orc/ADAS-2", "mine": True, "title": "ADAS-2: x"}
        index = {"mr:g/lmb!182": {"mr": other, "ticket": "ADAS-2", "thread": ""}}
        with mock.patch("orchestrator.agents.inbox.sessions.catalog", return_value=("", index)):
            out, gl = self._run(DevOpencode(triage=tri), FakeGit(os.path.join(self.tmp, "lmb"), dirty=False))
        reply = {r["thread"]: r["text"] for r in gl.replies}["t2"]
        self.assertTrue(reply.startswith("Взял: lmb!182 — детектор — на часы AppWare."), reply)
        self.assertIn("Остальное — за мной: добавить Ивана в ревьюеры; x!9: что-то в чужом", reply)
        q = self.ledger.work_items("queued")
        self.assertEqual(len(q), 1)
        payload = json.loads(q[0]["payload"])
        self.assertEqual(payload["mr"]["id"], "g/lmb!182")
        self.assertEqual(payload["items"][0]["to"], {"gl": {"mr": "g/lmb!150", "thread": "t2"}})
        self.assertIn("добавить Ивана", " ".join(v for k, v in self.ledger.states("").items() if "open" in k))
        # 05.12 adcu!3047: «Взял» в тред — ack-нота в ledger, итог работы правит её, а не пишет вторую
        from orchestrator.agents.inbox import status

        ack = json.loads(self.ledger.get_state(status.ACK + status.key(status.gl("g/lmb!150", "t2"))) or "{}")
        self.assertTrue(ack.get("ack"))

    def _other_mr_index(self):
        other = {"id": "g/lmb!182", "project": "g/lmb", "branch": "orc/ADAS-2", "mine": True, "title": "ADAS-2: x"}
        return {"mr:g/lmb!182": {"mr": other, "ticket": "ADAS-2", "thread": ""}}

    def test_fix_with_elsewhere_queues_other_mrs(self):
        """07.12 tsr!82: правка здесь и в соседних MR (tlr!61, adcu!3047) — соседние раньше уходили в deferred."""
        tri = {
            "items": [
                {
                    "n": 1,
                    "verdict": "fix",
                    "task": "убрать сырой режим",
                    "elsewhere": [{"mr": "lmb!182", "task": "убрать флаг"}],
                },
                {"n": 2, "verdict": "ignore"},
                {"n": 3, "verdict": "ignore"},
            ]
        }
        with mock.patch("orchestrator.agents.inbox.sessions.catalog", return_value=("", self._other_mr_index())):
            _, gl = self._run(DevOpencode(triage=tri), FakeGit(os.path.join(self.tmp, "lmb")))
        reply = {r["thread"]: r["text"] for r in gl.replies}["t1"]
        self.assertTrue(reply.startswith("Поправил в 1234567890ab"), reply)
        self.assertIn("Взял: lmb!182 — убрать флаг", reply)
        q = self.ledger.work_items("queued")
        self.assertEqual([json.loads(r["payload"])["mr"]["id"] for r in q], ["g/lmb!182"])
        from orchestrator.agents.inbox import status

        # «Поправил…» — не ack: итог работы в lmb!182 придёт отдельной нотой, а не затрёт эту
        self.assertFalse(self.ledger.get_state(status.ACK + status.key(status.gl("g/lmb!150", "t1"))))

    def test_fix_not_landed_leaves_other_mrs_alone(self):
        tri = {
            "items": [
                {
                    "n": 1,
                    "verdict": "fix",
                    "task": "убрать сырой режим",
                    "elsewhere": [{"mr": "lmb!182", "task": "убрать флаг"}],
                },
            ]
        }
        with mock.patch("orchestrator.agents.inbox.sessions.catalog", return_value=("", self._other_mr_index())):
            oc = DevOpencode(triage=tri, fix={"addressed": [], "skipped": []})
            self._run(oc, FakeGit(os.path.join(self.tmp, "lmb")))
        self.assertEqual(self.ledger.work_items("queued"), [])

    def test_owner_reply_in_handed_thread_is_a_decision(self):
        """Тред отдали мне (human) → мой ответ в нём — решение: снова триаж с пометкой ⚑, ответ демона в тред."""
        from orchestrator.agents.inbox.gitlab.queue import actionable

        mr = _mr()
        for i, t in enumerate(mr["threads"], 1):
            t["last_note_id"] = f"n{i}"
        gl = FakeGitlab([mr])
        gl.me = lambda: "me"
        git = FakeGit(os.path.join(self.tmp, "lmb"))
        services = stub_services(engine=DevOpencode(), gitlab=gl, git=git)
        ctx = Context(self.settings, services, self.ledger, Logger(quiet=True), dry_run=False)
        with mock.patch("orchestrator.agents.work.land_check", return_value=""):
            gitlab_comments_one(ctx, gl.mrs[0])  # TRIAGE: t2 — human
        t2 = gl.mrs[0]["threads"][1]
        self.assertEqual(self.ledger.get_state("fc.human.g/lmb!150#t2"), "n2")
        self.assertEqual([t["id"] for t in actionable(ctx, gl.mrs[0])], [])  # до моего ответа — тихо

        t2.update(last_author="me", last_note_id="n9", replies=[{"author": "me", "text": "Согласен, убираю"}])
        self.assertEqual([t["id"] for t in actionable(ctx, gl.mrs[0])], ["t2"])

        oc = DevOpencode(triage={"items": [{"n": 1, "verdict": "answer", "reply": "Убрал."}]})
        ctx.services.engine = oc
        with mock.patch("orchestrator.agents.work.land_check", return_value=""):
            gitlab_comments_one(ctx, gl.mrs[0])
        self.assertIn("⚑ тред отдавался владельцу", oc.runs[0]["prompt"])
        self.assertEqual(gl.replies[-1]["thread"], "t2")
        self.assertEqual(self.ledger.get_state("fc.human.g/lmb!150#t2"), "")  # решение выполнено

    def test_owner_reply_in_ordinary_thread_stays_answered(self):
        from orchestrator.agents.inbox.gitlab.queue import actionable

        mr = _mr()
        mr["threads"] = [
            {"id": "t3", "text": "x", "author": "nik", "last_author": "me", "last_note_id": "n5", "path": ""}
        ]
        gl = FakeGitlab([mr])
        gl.me = lambda: "me"
        ctx = Context(self.settings, stub_services(gitlab=gl), self.ledger, Logger(quiet=True), dry_run=False)
        self.assertEqual(actionable(ctx, mr), [])

    def test_owner_command_buried_by_status_reply_is_pending(self):
        """07.12 tsr!82: «Убери так же в tlr» ждало занятую сессию, затем итог прошлого задания (роль chat) встал
        последним — тред считался отвеченным. Неразобранная команда держит тред до ответа правок по ревью."""
        from orchestrator.agents.inbox.gitlab.queue import actionable
        from orchestrator.agents.inbox.gitlab.threads import mark_seen
        from orchestrator.services.disclosure import mark

        mr = _mr()
        reply = mark("Поправил в abc: убрал флаг.", "fix_comments")
        status = mark("Сделал: adcu приспособлен.", "chat")
        mr["threads"] = [
            {
                "id": "t7",
                "text": "Зачем нужна эта опция?",
                "author": "nik",
                "last_author": "me",
                "last_voice": "ai:chat",
                "last_note_id": "n4",
                "path": "",
                "replies": [
                    {"id": "n1", "author": "me", "text": "Согласен, убираю"},
                    {"id": "n2", "author": "me", "text": reply},
                    {"id": "n3", "author": "me", "text": "Убери так же в tlr"},
                    {"id": "n4", "author": "me", "text": status},
                ],
            }
        ]
        gl = FakeGitlab([mr])
        gl.me = lambda: "me"
        ctx = Context(self.settings, stub_services(gitlab=gl), self.ledger, Logger(quiet=True), dry_run=False)
        threads = actionable(ctx, mr)
        self.assertEqual([(t["id"], t["command_id"]) for t in threads], [("t7", "n3")])
        mark_seen(ctx, mr, threads[0])
        self.assertEqual(actionable(ctx, mr), [])  # разобрана — больше не держит
        mr["threads"][0]["replies"] = mr["threads"][0]["replies"][:2]  # команда уже отвечена правками
        mr["threads"][0]["last_note_id"] = "n2"
        self.assertEqual(actionable(ctx, mr), [])

    def test_handed_thread_retriaged_after_new_commit(self):
        """08.12 tlr!61: тред отдан мне (human), потом в MR новый коммит закрыл вопрос — тред снова в триаж,
        закэшированный вердикт не берётся; без нового коммита — тихо."""
        from orchestrator.agents.inbox.gitlab.queue import actionable
        from orchestrator.agents.inbox.gitlab.threads import handed_key, head_key, mark_seen
        from orchestrator.agents.inbox.gitlab.triage import cached_verdicts, store_verdicts
        from orchestrator.agents.inbox.gitlab.models import Verdict

        mr = _mr()
        mr["sha"] = "aaa"
        mr["threads"] = [
            {
                "id": "t8",
                "text": "Зачем опция?",
                "author": "nik",
                "last_author": "nik",
                "last_note_id": "n1",
                "path": "",
            }
        ]
        gl = FakeGitlab([mr])
        gl.me = lambda: "me"
        ctx = Context(self.settings, stub_services(gitlab=gl), self.ledger, Logger(quiet=True), dry_run=False)
        t = mr["threads"][0]
        mark_seen(ctx, mr, t)
        self.ledger.set_state(handed_key(mr, t), "n1")
        self.ledger.set_state(head_key(mr, t), "aaa")
        self.assertEqual(actionable(ctx, mr), [])
        mr["sha"] = "bbb"
        threads = actionable(ctx, mr)
        self.assertEqual([x["id"] for x in threads], ["t8"])
        store_verdicts(ctx, mr, [Verdict(thread=threads[0], n=1)])
        self.assertIsNone(cached_verdicts(ctx, mr, threads))

    def test_one_turn_fix_push_reply_and_description(self):
        git = FakeGit(os.path.join(self.tmp, "lmb"))
        oc = DevOpencode()
        out, gl = self._run(oc, git)
        tri, fix = oc.runs[0], oc.runs[1]
        self.assertEqual((tri["agent"], tri["resume"]), ("orc-dev", "ses_t"))  # сессия задачи, одна роль
        self.assertEqual(tri["prompt"].count("no longer available"), 1)
        self.assertEqual((fix["agent"], fix["resume"]), ("orc-dev", "ses_t"))  # та же сессия
        self.assertIn("#1 [a.cpp:10] публиковать сегмент", fix["prompt"])
        self.assertNotIn("#3", fix["prompt"])  # кодеру — только fix
        self.assertTrue(git.pushed)
        replies = {r["thread"]: r["text"] for r in gl.replies}
        self.assertTrue(replies["t1"].startswith("Поправил в 1234567890ab: сегмент"))
        self.assertIn("Остаётся (не закрыто этим MR, к обсуждению): перенос в позу", replies["t1"])
        self.assertNotIn("t2", replies)  # человеку — в GitLab молчим
        self.assertTrue(
            replies["t3"].rstrip().endswith("Описание MR поправлено.")
        )  # подпись ставит mark() в GitlabLive
        self.assertNotIn("правится", replies["t3"])  # фраза модели про описание вырезана
        self.assertIn("позже заполнит", gl.descriptions["g/lmb!150"])
        desc = next(r for r in oc.runs if "=== description ===" in r["prompt"])
        self.assertIn("- сегмент только на кадрах с замером", desc["prompt"])  # знает, что сделано
        self.assertEqual((out["fixed"], out["answered"], out["human"]), (1, 1, 1))

    def test_fix_cap_postpones_extra_threads(self):
        """Не больше max_fixes_per_mr правок за ход: лишние — без ответа, не человеку, не в дедуп."""
        self.settings = Settings(
            {"workspace": self.tmp, "builds": {"g/lmb": "true"}, "gitlab_comments": {"max_fixes_per_mr": 1}}
        )
        tri = {
            "items": [
                {"n": 1, "verdict": "fix", "task": "сегмент только на кадрах с замером"},
                {"n": 2, "verdict": "fix", "task": "переименовать"},
                {"n": 3, "verdict": "fix", "task": "добавить convert.cpp"},
            ]
        }
        oc = DevOpencode(triage=tri, fix={"addressed": [{"n": 1, "summary": "сегмент"}]})
        out, gl = self._run(oc, FakeGit(os.path.join(self.tmp, "lmb")))
        fix = next(r for r in oc.runs if "Внеси правки" in r["prompt"])
        self.assertIn("#1 [a.cpp:10]", fix["prompt"])
        self.assertNotIn("#2", fix["prompt"])
        self.assertNotIn("#3", fix["prompt"])
        self.assertEqual({r["thread"] for r in gl.replies}, {"t1"})
        self.assertEqual((out["fixed"], out["human"]), (1, 0))
        self.assertFalse(self.ledger.done("fc_seen", "g/lmb!150#t2#"))
        self.assertFalse(self.ledger.done("fc_handled", "g/lmb!150#t3"))

    def _snapshot(self):
        q = self.ledger._q
        return (
            [tuple(r) for r in q("SELECT kind, key FROM done ORDER BY kind, key")],
            [tuple(r) for r in q("SELECT key, val FROM state ORDER BY key")],
            [tuple(r) for r in q("SELECT kind, key, status FROM work ORDER BY id")],
        )

    def test_dry_leaves_ledger_state_untouched(self):
        """dry — только runs/audit: done, state (сессии, вердикты, pending) и work те же побайтно (ревью кода H6)."""
        before = self._snapshot()
        out, gl = self._run(DevOpencode(), FakeGit(os.path.join(self.tmp, "lmb")), dry=True)
        self.assertEqual(self._snapshot(), before)
        self.assertEqual(gl.replies, [])

    def test_pushed_but_cut_before_replies(self):
        """13.11, !248: push прошёл, ход оборвался до ответов — следующий прогон отвечает «Поправил в …»
        по сохранённому, не гоняя кодера (правка уже в ветке → «файлы не изменены» → человеку)."""
        self.ledger.set_state(
            "fc.pending.g/lmb!150",
            json.dumps({"sha": "deadbeef1234", "items": {"t1": "Поправил в deadbeef1234: сегмент только на кадрах."}}),
        )
        oc = DevOpencode(
            triage={
                "items": [
                    {"n": 1, "verdict": "answer", "reply": "Верно, так и есть (a.cpp:3)."},
                    {"n": 2, "verdict": "human"},
                ]
            }
        )
        out, gl = self._run(oc, FakeGit("/x", dirty=False))
        replies = {r["thread"]: r["text"] for r in gl.replies}
        self.assertEqual(replies["t1"], "Поправил в deadbeef1234: сегмент только на кадрах.")
        self.assertNotIn("старая линия уезжает", oc.runs[0]["prompt"])  # отвеченный тред в триаж не попал
        self.assertEqual(self.ledger.get_state("fc.pending.g/lmb!150"), "")
        self.assertTrue(self.ledger.done("fc_handled", "g/lmb!150#t1"))

    def test_pending_skipped_when_thread_moved(self):
        """После обрыва ревьюер дописал в тред — досылки нет, тред идёт в обычный триаж (аудит ponytail)."""
        self.ledger.set_state(
            "fc.pending.g/lmb!150",
            json.dumps(
                {"sha": "deadbeef1234", "items": {"t1": "Поправил в deadbeef1234: x."}, "last": {"t1": "old-note"}}
            ),
        )
        oc = DevOpencode(triage={"items": [{"n": 1, "verdict": "human"}, {"n": 2, "verdict": "human"}]})
        out, gl = self._run(oc, FakeGit("/x", dirty=False))
        self.assertNotIn("t1", {r["thread"] for r in gl.replies})
        self.assertIn("старая линия уезжает", oc.runs[0]["prompt"])  # тред — в триаже

    def test_push_records_pending_until_replied(self):
        git = FakeGit(os.path.join(self.tmp, "lmb"))
        self._run(DevOpencode(), git)
        self.assertEqual(self.ledger.get_state("fc.pending.g/lmb!150"), "")  # ответы ушли — очищено

    def test_dirty_but_nothing_committed_goes_to_human(self):
        """Аудит ponytail (H2): правка только в сабмодуле — dirty, а коммита нет: не пушим и не пишем «Поправил»."""
        git = FakeGit(os.path.join(self.tmp, "lmb"))
        git.commit_all = lambda wt, msg: []
        out, gl = self._run(DevOpencode(), git)
        self.assertFalse(git.pushed)
        self.assertNotIn("t1", {r["thread"] for r in gl.replies})
        self.assertEqual(out["fixed"], 0)

    def test_fix_without_diff_goes_to_human(self):
        out, gl = self._run(DevOpencode(), FakeGit("/x", dirty=False))
        self.assertNotIn("t1", {r["thread"] for r in gl.replies})
        self.assertEqual(out["human"], 2)

    def test_dry_writes_nothing_and_resets(self):
        git = FakeGit(os.path.join(self.tmp, "lmb"))
        with mock.patch("orchestrator.agents.work.dry_patch") as dry_patch:
            out, gl = self._run(DevOpencode(), git, dry=True)
        self.assertEqual(gl.replies, [])
        self.assertNotIn("g/lmb!150", gl.descriptions)
        self.assertFalse(git.pushed)
        dry_patch.assert_called_once()  # правка → патч, чекаут откатан
        self.assertEqual(dry_patch.call_args[0][0], git.path)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "var", "traces")))
        self.assertEqual(self.ledger.get_state("opencode.session.ADAS-1"), "ses_t")

    def test_fix_desc_not_applied_when_fix_did_not_land(self):
        """ldw!29: триаж fix с desc, правка не легла (нет чекаута) — описание не про несделанное."""
        tri = {"items": [{"n": 1, "verdict": "fix", "task": "optional<bool>", "desc": "флаг — optional<bool>"}]}
        oc = DevOpencode(triage=tri)
        out, gl = self._run(oc, None)
        self.assertNotIn("g/lmb!150", gl.descriptions)
        self.assertFalse(any("=== description ===" in r["prompt"] for r in oc.runs))

    def test_interrupted_coder_retries_not_human(self):
        """!254: ход кодера оборвался на останове демона — треды на правку не «решать человеку» и не в дедуп."""
        oc = DevOpencode(fix={})  # пустой ответ — ни addressed, ни skipped
        out, gl = self._run(oc, FakeGit("/x"))
        self.assertNotIn("t1", {r["thread"] for r in gl.replies})
        self.assertEqual(out["human"], 1)  # только тред, который и по триажу человеку
        self.assertFalse(self.ledger.done("fc_seen", "g/lmb!150#t1#n1"))

    def test_skipped_by_coder_goes_to_human(self):
        oc = DevOpencode(fix={"addressed": [], "skipped": [{"n": 1, "reason": "дизайн"}]})
        out, gl = self._run(oc, FakeGit("/x"))
        self.assertNotIn("t1", {r["thread"] for r in gl.replies})
        self.assertEqual(out["human"], 2)

    def test_bad_description_answer_keeps_original_and_no_claim(self):
        out, gl = self._run(DevOpencode(description="коротко"), FakeGit("/x"))
        self.assertNotIn("g/lmb!150", gl.descriptions)
        self.assertNotIn("Описание MR поправлено", json.dumps(gl.replies, ensure_ascii=False))


class TestVerdictCache(unittest.TestCase):
    """Сорвавшаяся попытка (push/прокси) — повтор без триажа, пока в треде нет новых реплик."""

    def test_cache_hit_until_new_reply(self):
        from orchestrator.agents.inbox.gitlab.triage import cached_verdicts, store_verdicts
        from orchestrator.agents.inbox.gitlab.models import Verdict

        tmp = tempfile.mkdtemp(prefix="vc_")
        ctx = Context(
            Settings({}), SimpleNamespace(), Ledger(os.path.join(tmp, "l.sqlite3")), Logger(quiet=True), dry_run=False
        )
        mr = _mr()
        threads = mr["threads"][:1]
        v = [Verdict("fix", task="t", thread=threads[0], n=1)]
        self.assertIsNone(cached_verdicts(ctx, mr, threads))
        store_verdicts(ctx, mr, v)
        self.assertEqual(cached_verdicts(ctx, mr, threads), v)
        newer = [{**threads[0], "last_note_id": "новая-реплика"}]
        self.assertIsNone(cached_verdicts(ctx, mr, newer))


class TestVoices(unittest.TestCase):
    def test_answered_by_voice(self):
        from orchestrator.agents.inbox.gitlab.queue import is_answered

        self.assertTrue(is_answered({"last_voice": "ai:fix_comments"}, "me"))
        self.assertFalse(is_answered({"last_voice": "me"}, "me"))  # мой ответ без подписи — реагируем
        self.assertFalse(is_answered({"last_voice": "ai:review"}, "me"))  # ассистент ревью — реагируем
        self.assertFalse(is_answered({"last_voice": "zein"}, "me"))
        self.assertTrue(is_answered({"last_author": "me"}, "me"))  # без разметки — как раньше


if __name__ == "__main__":
    unittest.main()


class CommitMsgTest(unittest.TestCase):
    def test_lists_threads(self):
        from orchestrator.agents.inbox.gitlab.fix import commit_msg
        from orchestrator.agents.inbox.gitlab.models import Verdict

        threads = [{"path": "a.cpp", "line": 3, "author": "zein"}, {"author": "ivan"}]
        threads = [Verdict(thread=t, n=n) for n, t in enumerate(threads, 1)]
        msg = commit_msg(threads, {1: "убрал persistent", 2: "переименовал"})
        self.assertTrue(msg.startswith("fix: review comments (2)\n\n"))
        self.assertIn("- zein (a.cpp:3): убрал persistent", msg)
        self.assertIn("- ivan: переименовал", msg)
        self.assertEqual(commit_msg(threads, {}), "fix: address review comments")
