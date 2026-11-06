"""core/session.py — ЗАДАЧА = СЕССИЯ: персистентный контекст задачи (тикет).

Урок ldw: flash-next слеп на изолированном комменте, но с полным контекстом задачи
(кросс-репо) решает верно. Значит контекст надо КОПИТЬ по задаче и переиспользовать,
а не пересобирать-и-забывать. Единица — тикет (не MR): задача кросс-репо, per-MR память
соседний MR не видит.

Механика компактизации портирована из agent-harness-course (context.py):
  • граница хвоста НИКОГДА не режет пару tool_call+результат (иначе API ломается);
  • при переполнении окна «голова» → сводка (отдельный вызов модели), хвост дословно;
  • указатели (jira-key, mr-url, file#symbol) живут в хвосте дословно — JIT раскрывает их.
Это и даёт flash-next ограниченный, но полный контекст.

Источник правды — локальный снапшот по тикету (атомарная запись, переживает кран).
Зеркало в Jira (читаемый коммент + вложение-трейс) делает отдельный слой (tasklog), не здесь.
Zero-dep: только stdlib.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

# роли, чей результат нельзя отрывать от своего вызова при компактизации
_TOOL = "tool"


# ---------------------------------------------------------------------------
# 1. Оценка размера (символы/4 — переносимо, как в курсе)
# ---------------------------------------------------------------------------
def approx_tokens(text: str) -> int:
    return max(1, len(text or "") // 4)


def message_tokens(m: dict) -> int:
    n = approx_tokens(m.get("content") or "")
    for c in m.get("tool_calls", []) or []:
        n += approx_tokens((c.get("name", "")) + json.dumps(c.get("arguments", {}), ensure_ascii=False))
    return n + 4  # служебные токены роли


def total_tokens(messages: list[dict]) -> int:
    return sum(message_tokens(m) for m in messages)


# ---------------------------------------------------------------------------
# 2. Починка «висящих» вызовов инструментов (сессия пережила кран)
# ---------------------------------------------------------------------------
def repair_dangling_tool_calls(messages: list[dict]) -> list[dict]:
    """Если процесс упал между вызовом инструмента и результатом — API откажет.
    Дописываем синтетический результат INTERRUPTED на каждый неотвеченный вызов."""
    out: list[dict] = []
    i = 0
    while i < len(messages):
        m = messages[i]
        out.append(m)
        i += 1
        if m.get("role") == "assistant" and m.get("tool_calls"):
            answered = set()
            while i < len(messages) and messages[i].get("role") == _TOOL:
                out.append(messages[i])
                answered.add(messages[i].get("tool_call_id"))
                i += 1
            for c in m["tool_calls"]:
                if c.get("id") not in answered:
                    out.append({"role": _TOOL, "tool_call_id": c.get("id"),
                                "content": "INTERRUPTED: результата нет. Если нужно — вызови снова."})
    return out


# ---------------------------------------------------------------------------
# 3. Компактизация
# ---------------------------------------------------------------------------
def select_cutoff(messages: list[dict], keep_tokens: int) -> int:
    """Индекс начала сохраняемого хвоста. Хвост не начинается с tool-результата.
    0 → сжимать нечего."""
    acc, i = 0, len(messages)
    while i > 0 and acc + message_tokens(messages[i - 1]) <= keep_tokens:
        acc += message_tokens(messages[i - 1])
        i -= 1
    if i == 0:
        return 0
    while i < len(messages) and messages[i].get("role") == _TOOL:
        i += 1
    if i >= len(messages):
        # весь хвост — результаты: сохраняем их вместе с вызовом
        i = len(messages) - 1
        while i > 0 and messages[i].get("role") == _TOOL:
            i -= 1
    return i


SUMMARY_PROMPT = """Ты сжимаешь историю работы над ЗАДАЧЕЙ, чтобы агент мог продолжить.
Сохрани ДОСЛОВНО все указатели: тикеты (ADAS-NNNNN), ссылки на MR, пути файлов, `file#symbol`,
имена веток, числа. Сохрани: цель задачи; принятые решения и ПОЧЕМУ; найденные факты;
что сделано и что осталось; открытые вопросы. Не придумывай. Кратко, списком."""


def _render(m: dict) -> str:
    if m.get("role") == _TOOL:
        return f"[результат] {(m.get('content') or '')[:500]}"
    calls = "".join(f"\n  → {c.get('name')}({json.dumps(c.get('arguments', {}), ensure_ascii=False)[:200]})"
                    for c in (m.get("tool_calls") or []))
    return f"[{m.get('role')}] {m.get('content', '')}{calls}"


def compact(backend, messages: list[dict], keep_tokens: int, model: str = "summary") -> list[dict]:
    """Заменить «голову» сводкой, хвост оставить дословно. backend.complete(prompt, model)->str."""
    cut = select_cutoff(messages, keep_tokens)
    if cut == 0:
        return messages
    head, tail = messages[:cut], messages[cut:]
    transcript = "\n".join(_render(m) for m in head)
    summary = backend.complete(SUMMARY_PROMPT + "\n\n" + transcript, model=model).strip()
    marker = {"role": "user", "compaction": True,
              "content": f"[СВОДКА ПРЕДЫДУЩЕЙ РАБОТЫ ПО ЗАДАЧЕ]\n{summary}\n[КОНЕЦ СВОДКИ]"}
    if tail and tail[0].get("role") == "user":
        return [marker, {"role": "assistant", "content": "Понял, продолжаю с учётом сводки."}, *tail]
    return [marker, *tail]


# ---------------------------------------------------------------------------
# 4. Снапшот транскрипта по тикету (write-ahead + атомарная запись)
# ---------------------------------------------------------------------------
class SessionStore:
    """Сессия задачи = JSON-снапшот по тикету. Атомарная запись (os.replace):
    либо старая версия, либо новая, никогда — половина. Переживает кран."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def path(self, sid: str) -> Path:
        if not re.fullmatch(r"[\w-]+", sid or ""):
            raise ValueError(f"недопустимый id сессии: {sid!r}")
        return self.root / f"{sid}.json"

    def load(self, sid: str) -> dict:
        p = self.path(sid)
        if not p.exists():
            return {"id": sid, "created": time.time(), "messages": []}
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {"id": sid, "created": time.time(), "messages": []}

    def save(self, session: dict) -> None:
        p = self.path(session["id"])
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(session, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, p)

    def list(self) -> list[str]:
        return sorted(p.stem for p in self.root.glob("*.json"))


# ---------------------------------------------------------------------------
# 5. TaskSession — обёртка над снапшотом тикета + политика компактизации
# ---------------------------------------------------------------------------
class TaskSession:
    """Задача как сессия: копим транскрипт по тикету, компактим при переполнении окна.

    Поток в агенте:
        ts = TaskSession.open(root, ticket, backend)      # или .from_ctx(ctx, ticket)
        ts.event("plan", plan_text)                        # план по шагам
        ts.event("decision", "covered", mr=mr_id, why=...) # узловые решения
        ts.compact_if_needed(); ts.save()                  # бюджет окна + персист
    Указатели (тикет/MR/файлы) писать в content дословно — компактизация их бережёт.
    """

    # Два РАЗНЫХ бюджета (окно flash-next ~256k токенов):
    #   recall_tokens   — сколько памяти задачи ВХОДИТ в промпт каждый вызов (digest).
    #                     Это защита «не забить окно»: мало → теряем контекст (ldw), много →
    #                     context rot + плата за весь вход. Остальное окно — под JIT-контекст
    #                     (диффы build_task_context), системный промпт и ответ.
    #   threshold/keep  — когда ХРАНИМЫЙ транскрипт сам сжимается в сводку (рост файла,
    #                     стоимость суммаризации), НЕ про окно модели.
    def __init__(self, store: SessionStore, session: dict, backend=None,
                 model: str = "summary", threshold_tokens: int = 160000,
                 keep_tokens: int = 48000, recall_tokens: int = 24000):
        self.store = store
        self.session = session
        self.backend = backend
        self.model = model
        self.threshold_tokens = threshold_tokens
        self.keep_tokens = keep_tokens
        self.recall_tokens = recall_tokens

    # --- конструкторы ----------------------------------------------------
    @classmethod
    def open(cls, root, ticket: str, backend=None, *, model: str = "summary",
             threshold_tokens: int = 160000, keep_tokens: int = 48000,
             recall_tokens: int = 24000) -> "TaskSession":
        store = SessionStore(root)
        return cls(store, store.load(ticket), backend, model=model,
                   threshold_tokens=threshold_tokens, keep_tokens=keep_tokens,
                   recall_tokens=recall_tokens)

    @classmethod
    def from_ctx(cls, ctx, ticket: str) -> "TaskSession":
        """Собрать из ctx: общий SessionStore из services (рядом с леджером),
        бэкенд — control-порт, бюджет — из settings."""
        store = getattr(ctx.services, "sessions", None)
        if store is None:  # фолбэк: рядом с файлом леджера
            base = os.path.dirname(getattr(ctx.ledger, "path", "") or "") or "."
            store = SessionStore(os.path.join(base, "sessions"))
        backend = getattr(getattr(getattr(ctx.services, "llm", None), "control", None), "backend", None)
        s = ctx.settings
        return cls(store, store.load(ticket), backend,
                   model=s.get("session.summary_model", "summary"),
                   threshold_tokens=int(s.get("session.threshold_tokens", 160000)),
                   keep_tokens=int(s.get("session.keep_tokens", 48000)),
                   recall_tokens=int(s.get("session.recall_tokens", 24000)))

    # --- запись ----------------------------------------------------------
    @property
    def messages(self) -> list[dict]:
        return self.session["messages"]

    def record(self, role: str, content: str, *, tool_calls=None, **extra) -> "TaskSession":
        m = {"role": role, "content": content}
        if tool_calls:
            m["tool_calls"] = tool_calls
        m.update(extra)
        self.messages.append(m)
        return self

    def user(self, content: str, **extra) -> "TaskSession":
        return self.record("user", content, **extra)

    def assistant(self, content: str, tool_calls=None, **extra) -> "TaskSession":
        return self.record("assistant", content, tool_calls=tool_calls, **extra)

    def tool(self, tool_call_id: str, content: str) -> "TaskSession":
        self.messages.append({"role": _TOOL, "tool_call_id": tool_call_id, "content": content})
        return self

    def event(self, kind: str, text: str, **meta) -> "TaskSession":
        """Структурная запись агента (план/решение/действие/результат) — API-безопасно
        как role=user с префиксом [KIND]; meta кладём рядом (не влияет на токены)."""
        return self.record("user", f"[{kind.upper()}] {text}", kind=kind, **meta)

    def record_trajectory(self, traj, label: str = "", result_head: int = 200,
                          final_chars: int = 2000) -> "TaskSession":
        """Записать ReAct-трейс КОМПАКТНО: вызов инструмента + голова результата + вывод.
        Полные дампы НЕ храним (указатели-не-дампы: grep/файлы восстановимы JIT)."""
        for s in getattr(traj, "steps", None) or []:
            args = ", ".join(f"{k}={v}" for k, v in (getattr(s, "args", {}) or {}).items())
            head = " ".join((getattr(s, "result", "") or "").split())[:result_head]
            self.event("tool", f"{s.name}({args}) → {head}", label=label)
        final = (getattr(traj, "final", "") or "").strip()
        if final:
            self.event("analysis", final[:final_chars], label=label)
        return self

    # --- обслуживание окна и персист ------------------------------------
    def tokens(self) -> int:
        return total_tokens(self.messages)

    def repair(self) -> "TaskSession":
        self.session["messages"] = repair_dangling_tool_calls(self.messages)
        return self

    def compact_if_needed(self) -> bool:
        """Сжать, если история больше порога и есть бэкенд. True — если компактнули."""
        if self.backend is None or self.tokens() <= self.threshold_tokens:
            return False
        self.session["messages"] = compact(self.backend, self.messages, self.keep_tokens, self.model)
        return True

    def save(self) -> "TaskSession":
        self.store.save(self.session)
        return self

    # --- recall ----------------------------------------------------------
    def summary(self) -> str:
        """Последняя сводка компактизации (для подмешивания в контекст recall)."""
        for m in reversed(self.messages):
            if m.get("compaction"):
                return m.get("content", "")
        return ""

    def thread_recall(self, thread_id: str) -> str:
        """Последнее решение по КОНКРЕТНОМУ треду (вердикт + why) — чистый per-thread
        recall для decide, вместо стены всех вердиктов сессии. '' если по треду пусто."""
        if not thread_id:
            return ""
        for m in reversed(self.messages):
            if m.get("kind") == "decision" and m.get("thread") == thread_id:
                verdict = (m.get("content") or "").replace("[DECISION]", "").strip()
                why = (m.get("why") or "").strip()
                ref = (m.get("ref") or "").strip()
                tail = " — ".join(x for x in (why, (f"ref {ref}" if ref else "")) if x)
                return verdict + (f" — {tail}" if tail else "")
        return ""

    def digest(self, max_chars: int | None = None) -> str:
        """Выжимка сессии для recall (как окно в курсе: сводка + N последних ходов).
        ВСЕГДА держим: сводку (несёт изначальную цель при сжатии) + ОТКРЫВАЮЩИЙ ход
        (изначальный вопрос треда) + самые свежие ходы под бюджет. Не слепой хвост:
        `[-max_chars:]` выкинул бы сводку/опенер. Бюджет — recall_tokens (×4 символа)."""
        if max_chars is None:
            max_chars = self.recall_tokens * 4
        summ = self.summary()
        rendered = [_render(m) for m in self.messages if not m.get("compaction")]
        if not rendered and not summ:
            return ""
        fixed = ([summ] if summ else []) + rendered[:1]        # сводка + открывающий ход
        budget = max_chars - sum(len(p) + 1 for p in fixed)
        recent, total = [], 0
        for r in reversed(rendered[1:]):                        # N последних ходов дословно
            if total + len(r) + 1 > budget:
                break
            recent.append(r)
            total += len(r) + 1
        recent.reverse()
        gap = ["… (пропущены промежуточные ходы) …"] if len(recent) < len(rendered) - 1 else []
        return "\n".join(fixed + gap + recent)
