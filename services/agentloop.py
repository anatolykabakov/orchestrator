"""Ограниченный read-only ReAct-цикл анализа (курс Модуль 2).

Пять правил хорошего цикла:
  1. На каждый tool_call — ровно один результат (даже на ошибку/неизвестный инструмент).
  2. Ошибка инструмента — ТЕКСТ модели, а не исключение харнесса.
  3. Валидация аргументов до выполнения.
  4. Лимит шагов (без него агент сожжёт бюджет).
  5. Лог траектории — имя, аргументы, результат каждого вызова.

Формат вызова — markdown, НЕ JSON (конвенция control-plane):
    === tool ===
    name: callers
    symbol: deactivateDriverAssist
Финал — любой ответ без блока `=== tool ===` (ревью-findings).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

_TOOL_RE = re.compile(r"===\s*tool\s*===(.*?)(?====|\Z)", re.DOTALL | re.IGNORECASE)


@dataclass
class Step:
    name: str
    args: dict
    result: str


@dataclass
class Trajectory:
    steps: list[Step] = field(default_factory=list)
    final: str = ""
    stopped: str = "final"   # final | step_limit


def parse_tool_call(text: str):
    """Вернуть (name, args) первого блока `=== tool ===` или None (финал)."""
    m = _TOOL_RE.search(text)
    if not m:
        return None
    name = None
    args = {}
    for line in m.group(1).strip().splitlines():
        if ":" not in line:
            continue
        k, _, v = line.partition(":")
        k, v = k.strip(), v.strip()
        if k == "name":
            name = v
        elif k:
            args[k] = v
    return (name, args) if name else None


def _run_native(control, system, user, tools, max_steps, log, truncate, max_tokens=None) -> Trajectory:
    """Нативный tool-loop через OpenAI function-calling (messages + tool_calls)."""
    schemas = [t.schema() for t in tools.values()]
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    traj = Trajectory()
    for _ in range(max_steps):
        msg = control.backend.chat(messages, model=control.model, tools=schemas,
                                   max_tokens=max_tokens)
        if control.usage:
            control.usage("analyze", user, msg.get("content") or "")
        tcs = msg.get("tool_calls") or []
        if not tcs:
            traj.final = msg.get("content") or ""
            return traj
        messages.append({"role": "assistant", "content": msg.get("content") or "",
                         "tool_calls": tcs})
        for tc in tcs:
            fn = tc.get("function") or {}
            name = fn.get("name", "")
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            tool = tools.get(name)
            if tool is None:
                result = f"ERROR: неизвестный инструмент {name}; есть: {sorted(tools)}"
            elif (err := tool.validate(args)) is not None:
                result = err
            else:
                try:
                    result = tool.handler(args)
                except Exception as e:  # noqa: BLE001 — ошибка инструмента = текст модели
                    result = f"ERROR: {type(e).__name__}: {e}"
            result = str(result)[:truncate]
            traj.steps.append(Step(name, args, result))
            if log:
                head = (result.splitlines() or [""])[0][:80]
                log.info(f"tool {name}({args}) -> {head}")
            messages.append({"role": "tool", "tool_call_id": tc.get("id"), "content": result})
    # бюджет инструментов исчерпан — заставляем выдать вывод БЕЗ новых вызовов
    messages.append({"role": "user", "content":
                     "Хватит исследовать. Выдай итоговый результат в требуемом формате "
                     "СЕЙЧАС, без новых вызовов инструментов."})
    msg = control.backend.chat(messages, model=control.model,
                               max_tokens=max_tokens)   # без tools → только текст
    if control.usage:
        control.usage("analyze", "final", msg.get("content") or "")
    traj.final = msg.get("content") or ""
    traj.stopped = "forced_final"
    return traj


def run_analysis(control, system: str, user: str, tools: dict,
                 max_steps: int = 4, log=None, truncate: int = 1500,
                 runbook: str = "", max_tokens: int | None = None) -> Trajectory:
    """Прогнать цикл на дешёвом Control-порту; вернуть траекторию + финальный текст.

    runbook, если задан, кладётся ПЕРВЫМ read-only источником (ориентир «где искать»),
    но с явным правилом «при расхождении с кодом верь коду» — паттерн orchestra knowledge.md.
    """
    if runbook.strip():
        user = ("# РУНБУК — читай ПЕРВЫМ (ориентир, не истина; "
                "при расхождении с кодом верь коду)\n"
                f"{runbook.strip()}\n\n# ЗАДАЧА\n{user}")
    # Реальная модель (qwen) говорит нативным function-calling; scripted — markdown-протоколом.
    # Выбор по ЯВНОМУ флагу native_tools, не по наличию chat() (chat есть и у scripted — для
    # system/user-split в decide, но tool-loop scripted ведёт markdown-протоколом).
    if getattr(control.backend, "native_tools", False):
        return _run_native(control, system, user, tools, max_steps, log, truncate, max_tokens)
    traj = Trajectory()
    transcript: list[str] = []
    for _ in range(max_steps):
        prompt = f"{system}\n\n{user}\n\n" + "\n".join(transcript)
        out = control.backend.complete(prompt, model=control.model, max_tokens=max_tokens)
        if control.usage:
            control.usage("analyze", prompt, out)

        call = parse_tool_call(out)
        if not call:
            traj.final = out
            return traj

        name, args = call
        tool = tools.get(name)
        if tool is None:
            result = f"ERROR: неизвестный инструмент {name}; есть: {sorted(tools)}"
        elif (err := tool.validate(args)) is not None:
            result = err
        else:
            try:
                result = tool.handler(args)             # ошибка → текст, не краш
            except Exception as e:  # noqa: BLE001
                result = f"ERROR: {type(e).__name__}: {e}"
        result = str(result)[:truncate]

        traj.steps.append(Step(name, args, result))
        if log:
            log.info(f"tool {name}({args}) -> {result.splitlines()[0] if result else ''}")
        transcript.append(
            f"=== tool ===\nname: {name}\n"
            + "\n".join(f"{k}: {v}" for k, v in args.items())
            + f"\n=== tool_result ===\nname: {name}\n{result}"
        )

    traj.stopped = "step_limit"
    traj.final = ""   # упёрлись в лимит — findings не собраны
    return traj
