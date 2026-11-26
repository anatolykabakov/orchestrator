"""session_archive — сессии закрытой работы в архив (docs/assistant_plan.md, этап 4).

MR влит или закрыт, тикет в Done — сессия opencode.session.<ключ> переезжает в opencode.session.archive.<ключ>:
каталог чата и ходы джоб её больше не продолжают (новая работа по тикету начнётся с карточки и восстановления
контекста), а «почему так сделали» через месяц — карточка (services/units) и, при нужде, форк архивной сессии.
"""

from __future__ import annotations

import re

from orchestrator.core import Produce, registry

PREFIX = "opencode.session."
ARCHIVE = "opencode.session.archive."
_TICKET = re.compile(r"^[A-Z][A-Z0-9]+-\d+$")
_MR = re.compile(r"^mr-(.+)-(\d+)$")


def _mr_ref(suffix: str, open_ids: set[str]) -> str:
    """mr-adas-infra-smoke-33 → id MR (ключ сессии — id с «/» и «!» → «-»; обратно — по открытым MR / проектам)."""
    m = _MR.match(suffix)
    if not m:
        return ""
    for mid in open_ids:
        if re.sub(r"[^\w.-]+", "-", mid) == suffix[3:]:
            return mid
    return ""


@registry.agent("session_archive.select")
def select(ctx, _p):
    """Ключи сессий, которые можно проверить: тикеты и MR (сессии тредов MM и форки — не трогаем)."""
    out = []
    for key, sid in ctx.ledger.states(PREFIX).items():
        suffix = key[len(PREFIX) :]
        if not sid or key.startswith(ARCHIVE) or suffix.startswith(("thread-", "glthread-", "archive.")):
            continue
        if _TICKET.match(suffix) or suffix.startswith("mr-"):
            out.append({"key": key, "suffix": suffix, "sid": sid})
    ctx.log.info(f"session_archive: сессий задач/MR — {len(out)}")
    return out


def _closed_tickets(ctx, keys: list[str]) -> set[str]:
    jira = ctx.services.jira
    if not keys or jira is None or not hasattr(jira, "search"):
        return set()
    done = set()
    for i in range(0, len(keys), 40):
        part = keys[i : i + 40]
        try:
            rows = jira.search(f"key in ({', '.join(part)}) AND statusCategory = Done", limit=len(part))
        except Exception:  # noqa: BLE001 — не узнали — в следующий раз
            continue
        done |= {r.get("key") or r.get("id") for r in rows or []}
    return done


@registry.agent("session_archive.run")
def run(ctx, items):
    """Закрытые → в архив. MR без тикета: влит/закрыт по GitLab (открытые MR — живые, не трогаем)."""
    gl = ctx.services.gitlab
    tickets = [it["suffix"] for it in items if _TICKET.match(it["suffix"])]
    closed = _closed_tickets(ctx, tickets)
    try:
        open_ids = {m["id"] for m in (gl.open_mrs() if gl is not None and hasattr(gl, "open_mrs") else [])}
    except Exception:  # noqa: BLE001
        return {"archived": 0, "error": "open_mrs недоступен"}
    archived = []
    for it in items:
        suffix = it["suffix"]
        if _TICKET.match(suffix):
            gone = suffix in closed
        else:
            mid = _mr_ref(suffix, open_ids)
            if mid:  # открыт — живой
                continue
            m = _MR.match(suffix)
            gone = bool(m) and _mr_gone(ctx, gl, suffix)
        if not gone:
            continue
        archived.append(suffix)
        if not ctx.dry_run:
            ctx.ledger.set_state(ARCHIVE + suffix, it["sid"])
            ctx.ledger.set_state(it["key"], "")
            eng = getattr(ctx.services, "opencode", None)
            if hasattr(eng, "archive_session"):  # и из списка страницы сессий (не удаляется, вернуть можно)
                eng.archive_session(it["sid"])
        ctx.ledger.audit("session.archive", suffix, "dry" if ctx.dry_run else "ok", it["sid"], run_id=ctx.run_id)
    ctx.log.info(f"session_archive: в архив — {len(archived)}: {', '.join(archived[:10])}")
    return {"archived": len(archived), "keys": archived}


def _mr_gone(ctx, gl, suffix: str) -> bool:
    """Сессия mr-… без открытого MR: состояние по audit (id MR, по которому демон работал) → GitLab mr_state."""
    rows = ctx.ledger._q(
        "SELECT DISTINCT target FROM audit WHERE target LIKE ? LIMIT 50", (f"%!{suffix.rsplit('-', 1)[-1]}",)
    )
    for (target,) in rows:
        if re.sub(r"[^\w.-]+", "-", target) == suffix[3:] and "!" in target:
            proj, _, iid = target.rpartition("!")
            try:
                return (gl.mr_state(proj, int(iid)) or {}).get("state") in ("merged", "closed")
            except Exception:  # noqa: BLE001
                return False
    return False


session_archive = registry.pipeline(
    "session_archive",
    [Produce(lambda ctx: None), select, run],
)
