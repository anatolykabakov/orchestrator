"""Слой LLM: два порта + markdown-разбор + офлайн ScriptedBackend (план §5).

🟦 Control — текст→текст (triage/judge/verify/review), дёшево, markdown НЕ JSON.
🟥 Coder   — агентная правка в чекауте; в реальном мире делегируется aider/claude-code,
             в MVP — ScriptedCoder, который «применяет» правку детерминированно офлайн.

Почему markdown, не JSON: урок local_coder — модели блуждают в tool-call-JSON;
control-plane разбираем блоками `=== ... ===` / `verdict:` / `reason:`.
"""
from __future__ import annotations

import re
from typing import Callable


# --------------------------------------------------------------------------
# Backend: источник «текст промпта -> текст ответа». ScriptedBackend — офлайн.
# В проде сюда встанет HTTP-клиент к claude CLI / openai-совместимому серверу.
# --------------------------------------------------------------------------
class ScriptedBackend:
    """Детерминированный бэкенд: правила (подстрока в промпте -> ответ)."""

    def __init__(self, rules: list[tuple[str, str]] | None = None,
                 default: str = "", responder: Callable[[str], str] | None = None,
                 verbose: bool = False):
        self.rules = rules or []
        self.default = default
        self.responder = responder
        self.verbose = verbose
        self.calls: list[str] = []
        self.trace: list[dict] = []          # [{model, in, out}] при verbose (паритет с QwenBackend)

    def complete(self, prompt: str, model: str = "scripted", max_tokens: int | None = None) -> str:
        self.calls.append(prompt)
        if self.responder is not None:
            out = self.responder(prompt)
        else:
            out = next((a for needle, a in self.rules if needle in prompt), self.default)
        if self.verbose:
            self.trace.append({"model": model, "in": prompt, "out": out})
        return out

    def chat(self, messages: list, model: str = "scripted", tools: list | None = None,
             tool_choice: str = "auto", max_tokens: int | None = None) -> dict:
        """Паритет с QwenBackend.chat: правила/responder матчим по склейке content'ов
        (тег ROLE:<role> из system остаётся видимым → офлайн-роутинг не ломается).
        trace пишем messages[]-ом — Runner (_io_str) рендерит chat корректно."""
        prompt = "\n\n".join(m.get("content", "") or "" for m in messages)
        self.calls.append(prompt)
        if self.responder is not None:
            out = self.responder(prompt)
        else:
            out = next((a for needle, a in self.rules if needle in prompt), self.default)
        if self.verbose:
            self.trace.append({"model": model, "in": messages, "out": out})
        return {"role": "assistant", "content": out}


# --------------------------------------------------------------------------
# Порты
# --------------------------------------------------------------------------
class Control:
    """Дешёвый text→text порт. Модель per-call (cost-routing по роли)."""

    def __init__(self, backend, model: str = "control", usage: Callable | None = None):
        self.backend = backend
        self.model = model
        self.usage = usage  # callable(role, prompt, answer) для учёта токенов/бюджета

    def _call(self, role: str, prompt: str) -> str:
        ans = self.backend.complete(prompt, model=self.model)
        if self.usage:
            self.usage(role, prompt, ans)
        return ans

    def triage(self, prompt: str) -> dict:
        return parse_triage(self._call("triage", prompt))

    def judge(self, prompt: str) -> dict:
        return parse_verdict(self._call("judge", prompt))

    def verify(self, prompt: str) -> dict:
        return parse_verdict(self._call("verify", prompt))

    def review(self, prompt: str) -> list[dict]:
        return parse_findings(self._call("review", prompt))


class Coder:
    """Дорогой агентный кодер. В MVP — scripted apply; в проде → aider/claude-code."""

    def __init__(self, backend, model: str = "coder", usage: Callable | None = None):
        self.backend = backend
        self.model = model
        self.usage = usage

    def implement(self, worktree: str, prompt: str, system: str = "") -> dict:
        """Вернуть сводку правки: {ok, files, diff_summary}."""
        ans = self.backend.complete(f"{system}\n\n{prompt}", model=self.model)
        if self.usage:
            self.usage("implement", prompt, ans)
        # ScriptedBackend возвращает markdown-сводку правки; парсим её же форматом.
        files = re.findall(r"^file:\s*(.+)$", ans, re.MULTILINE)
        ok = "status: ok" in ans.lower() or bool(files)
        return {"ok": ok, "files": [f.strip() for f in files], "diff_summary": ans.strip()}


# --------------------------------------------------------------------------
# Парсеры markdown-ответов (НЕ JSON)
# --------------------------------------------------------------------------
def _field(text: str, name: str, default: str = "") -> str:
    m = re.search(rf"^{re.escape(name)}:\s*(.*)$", text, re.MULTILINE | re.IGNORECASE)
    return m.group(1).strip() if m else default


def parse_triage(text: str) -> dict:
    """kind/readiness/summary из строк `kind: ...` и т.п."""
    return {
        "kind": _field(text, "kind", "chatter"),
        "readiness": _field(text, "readiness", "needs-info"),
        "summary": _field(text, "summary", ""),
    }


def parse_verdict(text: str) -> dict:
    """`verdict: ok|no` + `reason: ...`."""
    v = _field(text, "verdict", "no").lower()
    return {"ok": v in ("ok", "yes", "true", "pass"), "reason": _field(text, "reason", "")}


def parse_findings(text: str) -> list[dict]:
    """Блоки `=== finding ===` c полями file/line/severity/note."""
    out = []
    for block in re.split(r"^===\s*finding\s*===\s*$", text, flags=re.MULTILINE):
        block = block.strip()
        if not block:
            continue
        line = _field(block, "line", "0")
        out.append({
            "file": _field(block, "file"),
            "line": int(line) if line.isdigit() else 0,
            "severity": _field(block, "severity", "info"),
            "note": _field(block, "note"),
        })
    return out
