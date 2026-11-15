"""task_wait — задачи, отложенные до мержа чужого/своего MR, продолжаются сами.

План задачи пишет в needs «ждём мержа group/proj!N» (поле adas-spec, пакет, шаг другой команды). Раньше needs
оставался текстом, и задачу надо было вспомнить (ADAS-52713 ждёт adas-spec!159, ADAS-52774 — MR в navigation).
Теперь: в конце задачи ссылки на MR из needs → state task.<KEY>.wait; джоба по расписанию проверяет их состояние:
- все влиты → задание task.resume в очередь work (тот же task_one, запрос «дождались …, продолжай»);
- какой-то закрыт без мержа → «❗ к тебе» один раз, ожидание снимается (продолжать не по чему).
"""

from __future__ import annotations

import json
import re
import time

from ...core import ForEach, Produce, registry
from ..inbox import queue

PREFIX = "task."
SUFFIX = ".wait"
RESUME_KIND = "task.resume"
_MR = re.compile(r"\b([\w.-]+(?:/[\w.-]+)+)!(\d+)\b")


def refs(text: str) -> list[str]:
    """«ждём мержа adas/adas-spec!159 и navigation!12» → полные ссылки group/proj!N (короткие без группы — мимо)."""
    return list(dict.fromkeys(f"{p}!{n}" for p, n in _MR.findall(text or "")))


def remember(ctx, key: str, needs: str) -> list[str]:
    """Конец задачи: есть needs с MR — ждём их мержа. Нет — ожидание снимается (план уже не ждёт)."""
    if ctx.dry_run:
        return []
    want = refs(needs)
    skey = f"{PREFIX}{key}{SUFFIX}"
    if want:
        ctx.ledger.set_state(skey, json.dumps({"mrs": want, "needs": needs[:500], "since": time.time()},
                                              ensure_ascii=False))
    elif ctx.ledger.get_state(skey, ""):
        ctx.ledger.set_state(skey, "")
    return want


def select(ctx, _p):
    out = []
    for skey, val in ctx.ledger.states(PREFIX).items():
        if not skey.endswith(SUFFIX) or not val:
            continue
        try:
            out.append({"key": skey[len(PREFIX):-len(SUFFIX)], **json.loads(val)})
        except ValueError:
            continue
    ctx.log.info(f"task_wait: задач ждут мержа — {len(out)}")
    return out


@registry.agent("task_wait.check")
def check(ctx, item: dict) -> dict:
    gl = ctx.services.gitlab
    key, mrs = item["key"], item.get("mrs") or []
    states = {}
    for ref in mrs:
        proj, _, iid = ref.rpartition("!")
        try:
            states[ref] = (gl.mr_state(proj, int(iid)) or {}).get("state", "")
        except Exception:  # noqa: BLE001 — не узнали — подождём следующего раза
            states[ref] = ""
    closed = [r for r, st in states.items() if st == "closed"]
    skey = f"{PREFIX}{key}{SUFFIX}"
    if closed:
        ctx.report(key, f"❗ к тебе: задача ждала мержа {', '.join(closed)}, а он закрыт без мержа — продолжать "
                        f"не по чему; ждали: {item.get('needs', '')[:200]}", once=f"task_wait:{key}:closed:{','.join(closed)}")
        if not ctx.dry_run:
            ctx.ledger.set_state(skey, "")
        return {"ticket": key, "closed": closed}
    if mrs and all(st == "merged" for st in states.values()):
        why = f"дождались мержа {', '.join(mrs)} (было в needs: {item.get('needs', '')[:300]}) — продолжай отложенные шаги"
        wid = queue.enqueue(ctx, RESUME_KIND, f"{key}@{'+'.join(mrs)}", {"ticket": key, "request": why})
        if not ctx.dry_run:
            ctx.ledger.set_state(skey, "")
        ctx.report(key, f"влиты {', '.join(mrs)} — продолжение задачи в очереди", once=f"task_wait:{key}:{'+'.join(mrs)}")
        return {"ticket": key, "resumed": bool(wid)}
    return {"ticket": key, "waiting": [r for r, st in states.items() if st != "merged"]}


@queue.handler(RESUME_KIND)
def resume(ctx, payload) -> dict:
    from ..task import task_one

    return task_one(ctx, {"id": payload["ticket"], "request": payload.get("request", "")}) or {}


@registry.agent("task_wait.report")
def report(ctx, results):
    results = [r for r in results if r]
    ctx.log.info(f"task_wait готово: проверено {len(results)}, продолжено {sum(1 for r in results if r.get('resumed'))}")
    return {"checked": len(results), "details": results}


task_wait = registry.pipeline(
    "task_wait",
    [Produce(lambda ctx: None), select, ForEach(check, on_error="collect"), report],
)
