"""OpencodeService — единый адаптер к opencode на `ctx.services.engine`.

opencode = движок исполнения на локальном qwen (конфиг оркестратора ~/.config/orc/opencode/opencode.json — XDG_CONFIG_HOME, см. opencode_server.config_dir; ~/.config/opencode — ручной opencode на хосте).
Формы вызова:
  • run(prompt, cwd=…)  — агентный прогон в рабочем дереве (read/grep/edit/bash + MCP-тулзы),
                          возвращает (final_text, session_id). Правки НЕ коммитит (как claude.work);
                          коммит/пуш — отдельный шаг оркестрации.
  • ask(prompt)         — чистая трансформация (triage/decide): без рабочего дерева и правок.
Наблюдаемость: session_id возвращается наружу (хранится в ledger), транскрипт читаем через
`opencode session export` (export_session/dump_session).

Уроки спайка: не общий фоновый сервис хоста (рвался под частыми вызовами, не знает путей контейнера) — либо
`--standalone` (свой сервер на ход), либо свой постоянный `opencode serve` (core/services/engines/opencode_server, 23.11);
резюмить сессию ТОЛЬКО по реальному `ses_<id>` (произвольная строка в -s ломает прогон).
"""

from __future__ import annotations

from orchestrator import paths
import json
import os
import re
import subprocess
import tempfile

from orchestrator.core.slots import model_turn
from orchestrator.core.services.engines.base import EngineBase


def _bin() -> str:
    return os.path.expanduser(os.environ.get("OPENCODE_BIN", "~/.opencode/bin/opencode"))


_SERVER_DOWN = re.compile(
    r"ECONNREFUSED|Unable to connect|requires a password|Location not found|fetch failed|socket hang up", re.I
)


_ID_TOKEN = re.compile(r"^(?:[0-9a-f]{6,}|\d+|ses_\w+|[A-Z][A-Z0-9_]*)$")  # id прогона, номер, sid, ключ тикета


SESSION_CMD_TIMEOUT_S = 120  # export / delete сессии


def turn_kind(stream_path: str) -> str:
    """Тип хода из имени трассы: oc-review-full-20728edf-1.jsonl → review-full, oc-implement-finish-<run> →
    implement-finish; без трассы — пусто. Ключ opencode.effort по типу хода."""
    name = os.path.basename(stream_path or "").split(".", 1)[0]
    if not name.startswith("oc-"):
        return ""
    kind = []
    for tok in name[3:].split("-"):
        if _ID_TOKEN.match(tok):
            break
        kind.append(tok)
    return "-".join(kind)


def _env(cwd: str | None = None) -> dict:
    """Окружение opencode. PWD = cwd хода: opencode берёт каталог проекта как `root ?? PWD ?? cwd()`, и PWD демона
    (/workspace/atom) перебивал cwd — ревью во временном клоне читало ручные ~/atom/<репа> на чужих ветках
    (аудит сессий 21.11: каталог /workspace/atom у 709 из 736 сессий, в т.ч. 71 из 72 ходов фильтра ревью)."""
    # 22.11: модель читала окружение и secrets.env в поисках токена (ревью сессий ADAS-55324) — пароли и токены
    # в окружение opencode не передаём (демону они нужны, модели и MCP — нет: MCP берёт PAT из tokens.json)
    from orchestrator.core.services.identity import safe_env

    env = safe_env()
    env["PATH"] = os.path.dirname(_bin()) + os.pathsep + os.environ.get("PATH", "")
    if cwd:
        env["PWD"] = os.path.abspath(cwd)
    from orchestrator.core.services.engines.opencode_server import xdg_env

    env.update(xdg_env())  # свой каталог конфига оркестратора; ~/.config/opencode на хосте — для ручной работы
    return env


class OpencodeService(EngineBase):
    name = "opencode"

    def __init__(
        self,
        model: str = "local-server/halogen-qwen3.8-flash-next",
        timeout: int = 3000,
        log=None,
        server: bool = False,
        server_port: int = 49480,
        effort: dict | None = None,
    ):
        self.model = model
        self.timeout = timeout
        self.log = log
        # 26.11 (ревью сессий 25.11): рассуждения — 30–62% всего, что прошло через сессию; шаблон модели по умолчанию
        # xhigh («думай тщательно, проверяй альтернативы»). Вариант модели (`#low|medium|xhigh`, объявлены в
        # opencode.json — deploy/install.sh) — по агенту хода; нет варианта в конфиге — opencode берёт модель как есть
        self.effort = {str(k): str(v) for k, v in (effort or {}).items() if v}
        self.server = (
            server  # постоянный `opencode serve` (core/services/engines/opencode_server) вместо сервера на каждый ход
        )
        self.server_port = server_port

    def _model(self, model) -> str:
        m = str(model or self.model)
        return m if "/" in m else f"local-server/{m}"

    def _with_effort(self, m: str, agent: str | None = None, effort: str | None = None, stream_path: str = "") -> str:
        """model → model#<effort>: явный effort, иначе по типу хода (имя трассы), агенту, default."""
        table = getattr(self, "effort", {})
        eff = effort
        kind = turn_kind(stream_path).split("-")
        while not eff and kind and kind[0]:  # implement-finish → implement, triage-retry → triage
            eff = table.get("-".join(kind))
            kind = kind[:-1]
        eff = eff or table.get(agent or "") or table.get("default")
        return f"{m}#{eff}" if eff and "#" not in m else m

    def _backend(self, cwd: str | None) -> tuple[dict | None, list[str], dict]:
        """Куда идёт команда opencode → (сервер или None, аргументы, окружение). Одинаково для run, export и delete:
        без --server/--standalone CLI идёт в «background service» хоста со СВОЕЙ базой — 26.11 после переноса данных
        (XDG_DATA_HOME) export видел старую базу: сессии демона «не существовали», каждая задача стартовала холодно."""
        from orchestrator.core.services.engines import opencode_server

        srv = None if getattr(_LAST, "standalone", False) else self._srv()
        env = _env(cwd)
        if srv:
            env["OPENCODE_PASSWORD"] = srv["password"]
            return srv, ["--server", srv["url"]], env
        return None, ["--standalone"], env

    def run(
        self,
        prompt: str,
        *,
        cwd: str,
        agent: str | None = None,
        resume: str = "",
        model=None,
        timeout: int | None = None,
        stream_path: str = "",
        fork: bool = False,
        effort: str | None = None,
    ) -> tuple[str, str]:
        """Агентный прогон в cwd. Возвращает (final_text, session_id). Правки не коммитит.
        fork=True (с resume): ход в форке — видит историю, основная сессия не меняется; id форка."""
        from orchestrator.core.services.engines import opencode_server

        srv, where, env = self._backend(cwd)
        if srv:  # MCP подключается на директорию — до хода, иначе первый вызов «Unknown tool» (24.11)
            opencode_server.warm(srv, cwd, log=self.log)
        cmd = [_bin(), "run"] + where
        cmd += ["--format", "json", "--auto", "-m", self._with_effort(self._model(model), agent, effort, stream_path)]
        if agent:
            cmd += ["--agent", agent]
        if resume.startswith("ses_"):  # резюмим только по настоящему id opencode
            cmd += ["-s", resume] + (["--fork"] if fork else [])
        cmd.append(prompt)
        import contextlib
        import time as _time

        # 26.11 (ревью): тексты прошлого хода в этом потоке — не ответ этого (таймаут ниже их не перезаписывал, и
        # run_json брал «последний разборный» JSON чужого MR)
        _LAST.texts = []
        tq = t0 = _time.time()
        try:
            with model_turn(), opencode_server.active() if srv else contextlib.nullcontext():
                t0 = _time.time()  # ход — после захвата слота: ожидание слота отдельно (wait), не «долгий ход»
                if t0 - tq > 300 and self.log:
                    self.log.info(f"opencode run: ждал слот модели {round(t0 - tq)} с")
                r = subprocess.run(
                    cmd,
                    cwd=cwd,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=timeout or self.timeout,
                )
        except KeyboardInterrupt:
            # Ctrl-C в ручном cli убивает клиента, а ход на сервере шёл бы дальше и держал слот модели (аудит 28.11)
            if srv and resume.startswith("ses_") and not fork:
                opencode_server.interrupt(_bin(), _env(None), srv, resume)
            raise
        except subprocess.TimeoutExpired as e:
            sid_t = _session_id(
                e.output.decode("utf-8", "replace") if isinstance(e.output, bytes) else (e.output or "")
            )
            # таймаут до первого JSON-события — id из вывода нет; продолжали известную сессию (не форк) — это она
            # (аудит 28.11: ход оставался на сервере, а слот освобождался — третий ход на сервер с двумя слотами).
            # shortcut: новую сессию без события не найти безопасно — все ходы задач в одном cwd, session.active
            # отдаёт только id, «свою» не отличить от хода соседнего слота
            sid_t = sid_t or (resume if resume.startswith("ses_") and not fork else "")
            if srv and sid_t:
                # клиент убит — на сервере ход продолжился бы и занимал модель (23.11: +19,6 тыс. знаков впустую)
                ok = opencode_server.interrupt(_bin(), _env(None), srv, sid_t)
                if self.log:
                    self.log.warn(
                        f"opencode run: таймаут — ход {sid_t[:14]}… на сервере {'прерван' if ok else 'НЕ прерван'}"
                    )
            elif self.log:
                self.log.warn("opencode run: таймаут")
            self._record(agent, t0, tq, ok=False, rc="timeout")
            return "", sid_t  # сессия есть: вызывающий может попросить «итог сейчас» по собранному
        except FileNotFoundError:
            if self.log:
                self.log.warn(f"opencode не найден: {_bin()}")
            return "", ""
        if stream_path:
            try:
                os.makedirs(os.path.dirname(stream_path), exist_ok=True)
                with open(stream_path, "w", encoding="utf-8") as f:
                    f.write(r.stdout or "")
            except OSError:
                pass
        _LAST.texts = _all_texts(r.stdout)
        USAGE.update(usage(r.stdout))
        text = _final_text(r.stdout)
        # признаки — в stderr и не-JSON строках: в JSON-потоке лежат выводы инструментов (conan «Unable to connect»,
        # диффы с «fetch failed») — по ним гасили здоровый сервер (27.11, ревью)
        plain = "\n".join(x for x in (r.stdout or "").splitlines() if not x.lstrip().startswith("{"))
        down = not text and srv and _SERVER_DOWN.search(plain + "\n" + (r.stderr or ""))
        unknown = not text and "Unknown tool 'orc" in (r.stdout or "") and not getattr(_LAST, "retried", False)
        self._record(agent, t0, tq, ok=bool(text), rc=r.returncode, retry=bool(down or unknown))
        if down:
            # сервер не отвечает / не знает каталог — его в сторону и тот же ход по-старому, на своём сервере
            opencode_server.mark_bad(srv, self.log)
            # повтор без сервера — флагом потока, не общим self.server (27.11, ревью: гонка двух слотов оставляла
            # self.server=False навсегда — все ходы standalone, метки/архив сессий молча не работали)
            _LAST.standalone = True
            try:
                return self.run(
                    prompt,
                    cwd=cwd,
                    agent=agent,
                    resume=resume,
                    model=model,
                    timeout=timeout,
                    stream_path=stream_path,
                    fork=fork,
                )
            finally:
                _LAST.standalone = False
        if unknown:
            # 22.11 (ревью сессий lmb!151): первый вызов MCP — «Unknown tool» (серверы ещё подключались), ход умер
            # без ответа, и оркестратор слал тот же промпт заново с нуля; продолжаем ту же сессию
            sid0 = _session_id(r.stdout)
            if sid0:
                _LAST.retried = True
                try:
                    return self.run(
                        "MCP-серверы подключились. Повтори последний вызов инструмента и продолжи задачу выше.",
                        cwd=cwd,
                        agent=agent,
                        resume=sid0,
                        model=model,
                        timeout=timeout,
                        stream_path=stream_path,
                    )
                finally:
                    _LAST.retried = False
        if not text:
            # ошибка opencode — НЕ ответ модели: stderr раньше уходил ответом — «ревью» без ревью засчитывалось,
            # пути и детали окружения публиковались в тред (ревью кода, H4). Пусто → вызывающий видит сбой хода
            if self.log:
                self.log.warn(f"opencode run: нет ответа (rc={r.returncode}): {(r.stderr or '')[:300]}")
            if re.search(r"compaction\.failed|Compaction summary reached", (r.stdout or "") + (r.stderr or "")):
                # сессия переполнена и не сжимается — продолжать её бессмысленно (19.11 adcu!2918: 4 «правь сейчас»
                # в мёртвую сессию за день). USAGE уже помечает сжатие — следующая цепочка ротирует; вызывающему —
                # без sid, чтобы не слал «итог сейчас» туда же (ревью 26.11)
                if self.log:
                    self.log.warn("opencode run: сессия переполнена (compaction не удалась) — не продолжаю её")
                return "", ""
            return "", _session_id(r.stdout)
        return text, _session_id(r.stdout)

    def _record(self, agent, t0: float, tq: float, *, ok: bool, rc, retry: bool = False) -> None:
        """Учёт хода (model_turns.jsonl): dur — сам ход, wait — ожидание слота; retry — попытка, за которой повтор
        (не считать её отдельным сбоем). В run_json — запись там (с json_ok)."""
        import time as _time

        _LAST.turn = {
            "dur": round(_time.time() - t0, 1),
            "wait": round(t0 - tq, 1),
            "agent": agent or "",
            "ok": ok,
            "rc": rc,
        }
        if retry:
            _LAST.turn["retry"] = True
        if not getattr(_LAST, "in_json", False) or retry:
            record_turn(**_LAST.turn)
            if retry:
                _LAST.turn = {}

    def ask(self, prompt: str, *, model=None, timeout: int | None = None) -> str:
        """Чистая трансформация (без рабочего дерева/правок) — triage/decide/judge."""
        with tempfile.TemporaryDirectory(prefix="oc_ask_") as d:  # orc-reader: чистая трансформация, без правок (S2)
            final, sid = self.run(prompt, cwd=d, agent="orc-reader", model=model, timeout=timeout or 600)
            if sid:
                self.delete_session(sid, d)  # одноразовая (26.11: 111 сессий /tmp/oc_ask_* копились в базе)
        return final

    def ask_json(self, prompt: str, *, model=None, timeout: int | None = None):
        return _extract_json(self.ask(prompt, model=model, timeout=timeout))

    def run_json(
        self,
        prompt: str,
        *,
        cwd: str,
        agent=None,
        resume: str = "",
        model=None,
        timeout: int | None = None,
        stream_path: str = "",
        fork: bool = False,
        effort: str | None = None,
    ):
        """Агентный прогон (ReAct с инструментами/MCP) → (JSON из финального текста, session_id).
        Для заземлённого триажа: модель САМА ходит инструментами, потом отдаёт JSON последним сообщением.
        """
        _LAST.in_json, _LAST.turn = True, {}
        try:
            final, sid = self.run(
                prompt,
                cwd=cwd,
                agent=agent,
                resume=resume,
                model=model,
                timeout=timeout,
                stream_path=stream_path,
                fork=fork,
                effort=effort,
            )
        finally:
            _LAST.in_json = False
        data = _extract_json(final)
        if not (isinstance(data, dict) and data):
            # итоговый JSON бывает НЕ в последнем тексте: модель выдала итог, потом «продолжаю сбор» и упала на
            # битом вызове инструмента (ADAS-52487 — готовый план с вердиктом терялся). Берём последний разборный.
            for t in reversed(getattr(_LAST, "texts", []) or []):
                cand = _extract_json(t)
                if isinstance(cand, dict) and cand:
                    data = cand
                    break
        if getattr(_LAST, "turn", None):
            record_turn(**_LAST.turn, json_ok=bool(isinstance(data, dict) and data))
        return data, sid

    # --- наблюдаемость: чтение сессии opencode ---------------------------
    def _srv(self):
        from orchestrator.core.services.engines import opencode_server

        if not getattr(self, "server", False):
            return None
        return opencode_server.ensure(_bin(), _env(None), getattr(self, "server_port", 49480), self.log)

    def label_session(self, session_id: str, label: str) -> bool:
        """Префикс «[label] » в заголовке сессии (страница сессий: группировка поиском по задаче/MR). Заголовок
        opencode придумывает сам после первого хода — пока его нет, False (повторим на следующем сохранении)."""
        from orchestrator.core.services.engines.opencode_server import session_api

        if not (label and session_id.startswith("ses_")):
            return False
        srv = self._srv()
        info = session_api(srv, "GET", f"/api/session/{session_id}") or {}
        info = info.get("data", info) if isinstance(info, dict) else {}
        title = str(info.get("title") or "").strip()
        if not title:
            return False
        if title.startswith(f"[{label}]"):
            return True
        title = re.sub(r"^\[[^\]]+\]\s*", "", title)
        return session_api(srv, "PATCH", f"/api/session/{session_id}", {"title": f"[{label}] {title}"}) is not None

    def archive_session(self, session_id: str) -> bool:
        """Сессия закрытой задачи/влитого MR — в архив opencode (из списка страницы уходит, не удаляется)."""
        from orchestrator.core.services.engines.opencode_server import session_api

        if not session_id.startswith("ses_"):
            return False
        return session_api(self._srv(), "PATCH", f"/api/session/{session_id}", {"archived": True}) is not None

    def export_session(self, session_id: str, cwd: str) -> dict:
        if not session_id:
            return {}
        # stdout в файл, не в pipe: в pipe opencode обрывает вывод на 256 КБ (большие сессии с
        # файлами целиком) — посреди UTF-8 символа; декодируем без падения
        _, where, env = self._backend(cwd)
        with tempfile.TemporaryFile() as out:
            # тайм-аут (аудит 28.11): вызывается под session_chain / repo_lock — подвисший `opencode serve` держал бы
            # лок задачи вечно; не успел — «нет данных», как и при любой другой неудаче экспорта
            try:
                subprocess.run(
                    [_bin(), "session", "export", *where, session_id],
                    cwd=cwd,
                    env=env,
                    stdout=out,
                    stderr=subprocess.DEVNULL,
                    timeout=SESSION_CMD_TIMEOUT_S,
                )
            except subprocess.TimeoutExpired:
                return {}
            out.seek(0)
            raw = out.read().decode("utf-8", "replace")
        try:
            return json.loads(raw[raw.find("{") :] if "{" in raw else raw)
        except (json.JSONDecodeError, ValueError):
            return {}

    def delete_session(self, session_id: str, cwd: str) -> None:
        """Удалить сессию (одноразовый форк), основную не трогает."""
        if session_id.startswith("ses_"):
            _, where, env = self._backend(cwd)
            try:
                subprocess.run(
                    [_bin(), "session", "delete", *where, session_id],
                    cwd=cwd,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=SESSION_CMD_TIMEOUT_S,
                )
            except subprocess.TimeoutExpired:
                pass  # форк останется на сервере — не страшно, лок задачи не держим

    def session_exists(self, session_id: str, cwd: str) -> bool:
        """opencode знает эту сессию (резюм `-s` продолжит её, а не создаст новую пустую)."""
        return bool(session_id.startswith("ses_") and self.export_session(session_id, cwd))

    def dump_session(self, session_id: str, cwd: str, dest: str) -> str:
        data = self.export_session(session_id, cwd)
        if not data:
            return ""
        try:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "w", encoding="utf-8") as f:
                f.write(render_session_md(data))
            return dest
        except OSError:
            return ""


class FakeOpencode(EngineBase):
    """Заглушка движка для офлайна/тестов (ctx.services.engine без реального opencode)."""

    name = "opencode"

    def run(
        self,
        prompt,
        *,
        cwd,
        agent=None,
        resume="",
        model=None,
        timeout=None,
        stream_path="",
        fork=False,
        effort=None,
    ):
        return "", ""

    def delete_session(self, session_id, cwd):
        return None

    def ask(self, prompt, *, model=None, timeout=None):
        return ""

    def ask_json(self, prompt, *, model=None, timeout=None):
        return {}

    def run_json(
        self, prompt, *, cwd, agent=None, resume="", model=None, timeout=None, stream_path="", fork=False, effort=None
    ):
        return {}, ""

    def export_session(self, session_id, cwd):
        return {}

    def session_exists(self, session_id, cwd):
        return False

    def dump_session(self, session_id, cwd, dest):
        return ""


# ---------------------------------------------------------------------------
# Парсинг json-потока opencode run и рендер экспортированной сессии
# ---------------------------------------------------------------------------
USAGE: dict[str, dict] = {}  # sid → {"ctx": последний шаг, "peak": пик хода, "compacted": bool} (ротация сессий)


def usage(stdout: str) -> dict[str, dict]:
    """Поток `opencode run --format json` → {sid: {ctx, compacted}}: контекст последнего шага = input + кэш (основная
    часть контекста в кэше), сжатие — событие/часть compaction."""
    out: dict[str, dict] = {}
    for line in (stdout or "").splitlines():
        if not line.startswith("{"):
            continue
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        sid = e.get("sessionID") or ""
        if not sid:
            continue
        cur = out.setdefault(sid, {"ctx": 0, "compacted": False})
        part = e.get("part") or {}
        if e.get("type") == "step_finish" or part.get("type") == "step-finish":
            t = part.get("tokens") or {}
            c = t.get("cache") or {}
            cur["ctx"] = int(t.get("input", 0) or 0) + int(c.get("read", 0) or 0) + int(c.get("write", 0) or 0)
            # пик хода: сжатие/обрезка внутри хода занижают последний шаг (бэклог 29.11 — порог ротации по пику)
            cur["peak"] = max(cur.get("peak", 0), cur["ctx"])
        if "compaction" in (e.get("type") or "") or "compaction" in (part.get("type") or ""):
            cur["compacted"] = True
    return out


def _session_id(stdout: str) -> str:
    for line in (stdout or "").splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                sid = json.loads(line).get("sessionID")
            except json.JSONDecodeError:
                continue
            if sid:
                return sid
    return ""


_LAST = __import__("threading").local()  # тексты последнего хода потока (run → run_json)


def _turns_log() -> str:
    pkg = paths.ROOT
    return os.path.join(os.environ.get("ORC_STATE") or os.path.join(pkg, "var"), "model_turns.jsonl")


def record_turn(**kw) -> None:
    """Строка о ходе модели (длительность, есть ли итог, разобран ли JSON) — здоровье модели в дайджесте."""
    import time as _time

    # пишет только cli (демон, ручной run) — ORC_TURN_LOG=1; тесты и скрипты по умолчанию нет (26.11: 96 записей
    # тестовых прогонов в обход tests/__init__ попали в «модель за сутки»)
    if os.environ.get("ORC_TURN_LOG", "0") != "1":
        return
    try:
        with open(_turns_log(), "a", encoding="utf-8") as f:
            f.write(json.dumps({"at": _time.time(), **kw}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _all_texts(stdout: str) -> list[str]:
    """Все текстовые части хода по порядку."""
    out = []
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("type") == "text":
            t = (ev.get("part") or {}).get("text", "")
            if t:
                out.append(t)
    return out


def _final_text(stdout: str) -> str:
    last = ""
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("type") == "text":
            last = (ev.get("part") or {}).get("text", "") or last
    return last


def _close_brackets(s: str) -> str:
    """Дописать недостающие закрывающие скобки (модель обрывает JSON на последней `}`) и заменить не ту закрывающую
    на ожидаемую. 26.11 rc!1: массив items закрыт `}` (`…}}}` вместо `…}]}`) — внешний объект не разбирался,
    брался вложенный пункт без items, вердикт fix по треду ушёл человеку."""
    out, stack, in_str, esc = [], [], False, False
    for ch in s:
        if in_str:
            esc = ch == "\\" and not esc
            if ch == '"' and not esc:
                in_str = False
            out.append(ch)
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]" and stack:
            ch = stack.pop()
        out.append(ch)
    return "".join(out) + "".join(reversed(stack)) if not in_str else s


def _loads(s: str):
    """json.loads(strict=False) + починка неэкранированных кавычек внутри строк: модель пишет
    «Must come after "lmb"» прямо в значении (08.12 триаж tsr!82: итог elsewhere → tlr!61 не разобрался, тред ушёл
    человеку). Ошибка «Expecting ',' / ':' delimiter» — значит, строку закрыла кавычка перед ней: экранируем и снова."""
    for _ in range(64):
        try:
            return json.loads(s, strict=False)
        except json.JSONDecodeError as e:
            q = s.rfind('"', 0, e.pos)
            if not e.msg.startswith(("Expecting ',' delimiter", "Expecting ':' delimiter")) or q <= 0:
                raise
            s = s[:q] + '\\"' + s[q + 1 :]
    raise ValueError("слишком много неэкранированных кавычек")


def _extract_json(text: str):
    """Достать JSON из ответа модели (возможен ```json, текст вокруг, оборванная скобка в конце).
    strict=False: модель пишет переносы строк прямо внутри строк (описание тикета) — принимаем."""
    s = (text or "").strip()
    try:  # весь ответ — JSON (в строках бывает ``` с кодом: блок ``` из середины строки — не JSON)
        return json.loads(s, strict=False)
    except (json.JSONDecodeError, ValueError):
        pass
    if "```" in s:
        import re

        # 26.11 (ревью): первый блок ```cpp из рассуждения или из строки reply давал {} — блоки с конца, json — первыми
        blocks = re.findall(r"```([\w-]*)\s*(.+?)```", s, re.DOTALL)
        for lang, body in sorted(reversed(blocks), key=lambda b: b[0] not in ("json", "")):
            try:
                v = _loads(body.strip())
            except (json.JSONDecodeError, ValueError):
                continue
            if isinstance(v, (dict, list)):
                return v
    # Рассуждение перед JSON бывает со своими скобками (`x{true}`, `{}` в коде) — первая `{`
    # тогда не начало ответа. Берём ПОСЛЕДНИЙ цельный объект верхнего уровня (raw_decode с
    # каждой `{`; разобранный перескакиваем, чтобы не взять вложенный).
    dec, k, last = json.JSONDecoder(strict=False), s.find("{"), None
    while k >= 0:
        try:
            obj, end = dec.raw_decode(s, k)
            if isinstance(obj, dict) and obj:
                last = obj
            k = s.find("{", end)
        except (json.JSONDecodeError, ValueError):
            try:  # ответ оборван (нет последних скобок) — объект с этой `{` до конца текста
                obj = json.loads(_close_brackets(s[k:]), strict=False)
                if isinstance(obj, dict) and obj:
                    last = obj
                    break
            except (json.JSONDecodeError, ValueError):
                pass
            k = s.find("{", k + 1)
    if last is not None:
        return last
    i, j = s.find("{"), s.rfind("}")
    for cand in (s[i : j + 1] if 0 <= i < j else "", _close_brackets(s[i:]) if i >= 0 else ""):
        if not cand:
            continue
        try:
            return json.loads(cand, strict=False)
        except (json.JSONDecodeError, ValueError):
            continue
    return {}


def render_session_md(data: dict) -> str:
    """JSON сессии opencode (`session export`) → человекочитаемый md."""
    if not data:
        return "(сессия пуста или не найдена)"
    info = data.get("info", {})
    model = info.get("model") or {}
    tok = info.get("tokens", {})
    out = [
        f"# opencode session {info.get('id', '')}",
        f"model: {model.get('providerID', '')}/{model.get('id', '')} · "
        f"tokens in/out/reason: {tok.get('input', 0)}/{tok.get('output', 0)}/{tok.get('reasoning', 0)}",
    ]
    hod = 0
    for m in data.get("messages", []):
        t = m.get("type")
        if t == "user":
            out.append(f"\n**[запрос]** {(m.get('text') or '').strip()[:4000]}")
        elif t == "assistant":
            for part in m.get("content", []):
                pt = part.get("type")
                if pt == "reasoning":
                    out.append(f"\n_(мысль)_ {(part.get('text') or '').strip()}")
                elif pt == "text":
                    out.append(f"\n{(part.get('text') or '').strip()}")
                elif pt == "tool":
                    hod += 1
                    st = part.get("state") or {}
                    inp = json.dumps(st.get("input", {}), ensure_ascii=False)
                    res = str(st.get("output") or st.get("status") or "")[:1500]
                    out.append(f"\n### Ход {hod}: **{part.get('tool')}** `{inp[:400]}`\n```\n{res}\n```")
        elif t == "idle":
            out.append(f"\n_(итог: {m.get('outcome')})_")
    return "\n".join(out)
