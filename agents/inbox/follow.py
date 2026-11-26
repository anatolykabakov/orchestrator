"""inbox/follow — слежение за тредами Mattermost по моей работе (docs/assistant_plan.md, этап 2; пайплайн mm_follow).

Люди обсуждают мою работу, не отмечая меня: «результат проверки !33: sync помогает, но проверка падает ложно…» —
новая информация по единице работы, которая раньше доходила, только если меня отметили. Теперь:
- какие треды: где отвечал чат (@qwen, упоминание — привязка mm.thread.<root>.session) и где есть ссылка на мой
  открытый MR или тикет в работе (поиск MM по ключу тикета / merge_requests/N, раз в chat.follow_discover_min);
  state mm.follow.<root> = {unit, channel, since, last_at, checked};
- новое сообщение в треде (не моё, не бот, не ответ ассистента, без @меня/@qwen — те идут своим путём) — короткий
  ход без инструментов: info — факт по работе → журнал карточки (services/units), меняет план → «❗ к тебе»;
  ask — вопрос/просьба ко мне без @ → как упоминание (inbox/mention: помогу ли, ответ / правка / к тебе);
  noise — ничего. В тред по info ничего не пишем: слежение даёт прежде всего память;
- снимаю слежение: 7 дней без новых сообщений, работа закрыта (единицы нет в каталоге).
chat.follow: on|off.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import time

from orchestrator.core import ForEach, Produce, registry
from orchestrator.services import units
from orchestrator.agents import prompts
from orchestrator.agents.taskctx import READER, engine, workspace
from orchestrator.agents.inbox import core, sessions

FOLLOW_TRIES = 3  # подряд неразобранных ответов модели на тред — дальше сообщения пропускаются
PREFIX = "mm.follow."
QUIET_DAYS = 7
_BOT = re.compile(r"bot", re.I)


def on(ctx) -> bool:
    return str(ctx.settings.get("chat.follow", "on")).lower() not in ("off", "false", "0", "no")


def follow(ctx, root: str, unit: str, channel: str = "") -> None:
    """Начать (или продлить) слежение за тредом root по единице работы unit."""
    if ctx.dry_run or not root or not unit:
        return
    key = PREFIX + root
    cur = _get(ctx, root)
    if cur.get("unit") == unit:
        return
    now = time.time()
    ctx.ledger.set_state(
        key,
        json.dumps(
            {
                "unit": unit,
                "channel": channel or cur.get("channel", ""),
                "since": cur.get("since", now),
                "last_at": cur.get("last_at", now),
                "checked": 0,
            },
            ensure_ascii=False,
        ),
    )


def _get(ctx, root: str) -> dict:
    try:
        return json.loads(ctx.ledger.get_state(PREFIX + root, "") or "{}") or {}
    except ValueError:
        return {}


def _set(ctx, root: str, d: dict) -> None:
    if not ctx.dry_run:
        ctx.ledger.set_state(PREFIX + root, json.dumps(d, ensure_ascii=False) if d else "")


def discover(ctx, index: dict) -> int:
    """Треды со ссылкой на мою работу за последние сутки → слежение. Не чаще chat.follow_discover_min."""
    mm = ctx.services.mattermost
    if not hasattr(mm, "search"):
        return 0
    period = int(ctx.settings.get("chat.follow_discover_min", 10)) * 60
    last = float(ctx.ledger.get_state("mm.follow_discover.at", "0") or 0)
    if time.time() - last < period:
        return 0
    if not ctx.dry_run:
        ctx.ledger.set_state("mm.follow_discover.at", str(time.time()))
    from orchestrator.agents.inbox.mm import _from_daemon

    after = (dt.date.today() - dt.timedelta(days=1)).isoformat()
    n = 0
    for key, t in index.items():
        if key.startswith("task:"):
            unit, term, need = key[5:], f'"{key[5:]}"', key[5:]
        elif key.startswith("mr:"):
            mr = t["mr"]
            unit, term = units.unit(mr, t.get("ticket", "")), f'"merge_requests/{mr["id"].rsplit("!", 1)[-1]}"'
            need = f"{mr['project']}/-/merge_requests/{mr['id'].rsplit('!', 1)[-1]}"
        else:
            continue
        try:
            posts = mm.search(f"{term} after:{after}", limit=20)
        except Exception:  # noqa: BLE001 — поиск best-effort
            continue
        for p in posts:
            text = p.get("text") or ""
            if need not in text and not (key.startswith("mr:") and f"{t['mr']['id'].rsplit('/', 1)[-1]}" in text):
                continue
            if _from_daemon(text) or not p.get("root_id"):
                continue
            if not _get(ctx, p["root_id"]):
                follow(ctx, p["root_id"], unit, p.get("channel_id", ""))
                n += 1
    return n


@registry.agent("mm_follow.select")
def select(ctx, _p):
    """Отслеживаемые треды: давно не проверенные первыми; заодно — обнаружение новых и снятие закрытых."""
    if not on(ctx) or getattr(ctx.services, "mattermost", None) is None:
        return []
    _, index = sessions.catalog(ctx)
    found = discover(ctx, index)
    live = {units.unit_of_key(k) or k for k in index} | {v.get("ticket") for v in index.values() if v.get("ticket")}
    rows = []
    for skey, val in ctx.ledger.states(PREFIX).items():
        try:
            d = json.loads(val or "{}")
        except ValueError:
            continue
        if not d:
            continue
        root = skey[len(PREFIX) :]
        if d.get("unit") not in live or time.time() - d.get("last_at", 0) > QUIET_DAYS * 86400:
            _set(ctx, root, {})  # работа закрыта или тред затих — не следим
            continue
        rows.append({"root": root, **d})
    rows.sort(key=lambda r: r.get("checked", 0))
    take = rows[: int(ctx.settings.get("chat.follow_per_run", 10))]
    ctx.log.info(f"mm_follow: слежу за {len(rows)} тредами (новых {found}), проверяю {len(take)}")
    return take


def _me(ctx) -> str:
    mm = ctx.services.mattermost
    try:
        return getattr(mm.me(), "username", "") if hasattr(mm, "me") else ""
    except Exception:  # noqa: BLE001
        return ""


def _owner(ctx, me: str) -> str:
    """«Анатолий Кабаков (@anatoly.kabakov)» — кого модель считает владельцем (иначе «вопрос ко мне» = любой вопрос)."""
    mm = ctx.services.mattermost
    try:
        u = mm.me() if hasattr(mm, "me") else None
        name = f"{getattr(u, 'first_name', '') or ''} {getattr(u, 'last_name', '') or ''}".strip()
    except Exception:  # noqa: BLE001
        name = ""
    return f"{name} (@{me})" if name else f"@{me}"


def _marks(ctx, unit: str, me: str) -> list[str]:
    """Признаки «про мою работу» в сообщении: ключ тикета / номер MR, логин, имя."""
    out = [me.lower()] if me else []
    if unit.startswith("mr:"):
        out += [f"merge_requests/{unit.rsplit('!', 1)[-1]}", unit[3:].rsplit("/", 1)[-1].lower()]
    else:
        out.append(unit.lower())
    mm = ctx.services.mattermost
    try:
        first = (getattr(mm.me(), "first_name", "") or "").lower() if hasattr(mm, "me") else ""
    except Exception:  # noqa: BLE001
        first = ""
    if len(first) >= 4:
        out.append(first[:-1])  # «Анатоли» — Анатолий / Анатолию / Анатолия
    return [m for m in out if m]


@registry.agent("mm_follow.check")
def check(ctx, item: dict) -> dict:
    """Новые сообщения треда → info (в карточку) / ask (как упоминание) / noise."""
    from orchestrator.services.disclosure import is_ai

    mm, root, unit = ctx.services.mattermost, item["root"], item["unit"]
    try:
        posts = mm.thread(root)
    except Exception as e:  # noqa: BLE001
        return {"root": root, "error": type(e).__name__}
    me, trig = _me(ctx), str(ctx.settings.get("chat.trigger", "@qwen")).lower()
    new = [p for p in posts if p.get("at", 0) > item.get("last_at", 0)]
    last_at = max([item.get("last_at", 0)] + [p.get("at", 0) for p in posts])
    todo = [
        p
        for p in new
        if p.get("author") != me
        and not _BOT.search(str(p.get("author", "")))
        and not is_ai(p.get("text", ""))
        and trig not in p.get("text", "").lower()
        and (not me or f"@{me}".lower() not in p.get("text", "").lower())
        and not core.seen(ctx, "chat", p.get("post_id", ""))  # уже разобрал чат (упоминание) — не второй ход
    ]
    state = {k: item[k] for k in ("unit", "channel", "since") if k in item}
    state.update(last_at=last_at, checked=time.time())  # fails не переносим: новый разбор — с нуля
    if len(posts) > int(ctx.settings.get("chat.follow_big_thread", 40)):
        # тред-канал команды (сотни сообщений): одна ссылка на тикет не делает его тредом работы — берём только
        # сообщения со ссылкой на работу или с моим именем
        marks = _marks(ctx, unit, me)
        todo = [p for p in todo if any(m in p.get("text", "").lower() for m in marks)]
    if not todo:
        _set(ctx, root, state)
        return {"root": root, "new": 0}
    todo = todo[-int(ctx.settings.get("chat.follow_posts_per_thread", 5)) :]
    tracedir = os.path.join(os.path.dirname(ctx.ledger.path), "traces")
    thread_txt = "\n".join(
        f"{p.get('author', '?')}: {' '.join(p['text'].split())[:400]}" for p in posts if p not in todo
    )[-3000:]
    new_txt = "\n".join(
        f"#{i} {p.get('author', '?')}: {' '.join(p['text'].split())[:800]}" for i, p in enumerate(todo, 1)
    )
    data, _ = engine(ctx, "chat").run_json(
        prompts.render(
            "chat.follow",
            owner=_owner(ctx, me),
            unit=unit,
            card=units.hint(ctx.ledger, unit) or "(пусто)",
            thread=thread_txt,
            new=new_txt,
        ),
        cwd=workspace(ctx),
        agent=READER,
        stream_path=os.path.join(tracedir, f"oc-follow-{ctx.run_id}.jsonl"),
    )
    if not isinstance(data, dict) or "items" not in data:
        # 23.11 тред 18izm6ir: 19 прогонов подряд «не разобран» — модель на одних и тех же сообщениях каждый тик.
        # Повторяем до FOLLOW_TRIES раз, потом сообщения считаем просмотренными (last_at сдвигается)
        fails = int(item.get("fails", 0)) + 1
        if fails < FOLLOW_TRIES:
            _set(ctx, root, {**{k: item[k] for k in item if k != "fails"}, "fails": fails})
            raise RuntimeError(f"mm_follow {root}: ответ не разобран — повторю ({fails}/{FOLLOW_TRIES})")
        ctx.log.warn(f"mm_follow {root}: ответ не разобран {fails} раз — сообщения ({len(todo)}) пропускаю")
        _set(ctx, root, state)
        return {"root": root, "new": len(todo), "skipped": "не разобран"}
    counts = {"info": 0, "ask": 0, "noise": 0}
    for it in core.by_n(data).items():
        n, v = it
        if not 1 <= n <= len(todo):
            continue
        p, kind = todo[n - 1], str(v.get("kind") or "noise")
        link = mm.permalink(p["post_id"]) if hasattr(mm, "permalink") else ""
        if kind == "info" and str(v.get("fact") or "").strip():
            fact = " ".join(str(v["fact"]).split())[:240]
            units.event(ctx.ledger, unit, "MM", f"{p.get('author', '?')}: {fact}", link, dry=ctx.dry_run)
            if v.get("change"):
                core.to_human(
                    ctx,
                    unit,
                    f"[тред]({link})" if link else "тред",
                    f"новое по работе: {fact}",
                    once=f"follow:{p['post_id']}",
                )
        elif kind == "ask":
            _ask(ctx, p, root, item)
        else:
            kind = "noise"
        counts[kind if kind in counts else "noise"] += 1
        ctx.ledger.audit(
            f"mm_follow.{kind}",
            p["post_id"],
            "dry" if ctx.dry_run else "ok",
            f"{unit} {str(v.get('fact') or v.get('why') or '')[:80]}",
            run_id=ctx.run_id,
        )
    _set(ctx, root, state)
    return {"root": root, "unit": unit, **counts}


def _ask(ctx, p: dict, root: str, item: dict) -> None:
    """Вопрос/просьба ко мне без @ — тем же путём, что упоминание (помогу ли → сессия → решение)."""
    from orchestrator.agents.inbox import mention
    from orchestrator.agents.inbox.mm import _thread_block

    if core.seen(ctx, "chat", p["post_id"]):
        return
    msg = {
        "post_id": p["post_id"],
        "channel_id": item.get("channel") or p.get("channel_id", ""),
        "root_id": root,
        "author": p.get("author", "?"),
        "text": p.get("text", ""),
        "from_other": True,
    }
    try:
        mention.handle(ctx, msg, msg["text"].strip(), _thread_block(ctx, msg))
    except Exception as e:  # noqa: BLE001 — вопрос не потерян: к тебе
        core.to_human(
            ctx,
            item["unit"],
            "вопрос в треде",
            f"{p.get('author')}: {p.get('text', '')[:120]} " f"(не разобрал: {type(e).__name__})",
            once=f"follow-ask:{p['post_id']}",
        )


@registry.agent("mm_follow.report")
def report(ctx, results):
    results = [r for r in results if isinstance(r, dict)]
    s = {k: sum(r.get(k, 0) for r in results) for k in ("info", "ask", "noise")}
    ctx.log.info(f"mm_follow готово: тредов {len(results)}, info={s['info']} ask={s['ask']} noise={s['noise']}")
    return {"threads": len(results), **s}


mm_follow = registry.pipeline(
    "mm_follow",
    [Produce(lambda ctx: None), select, ForEach(check, on_error="collect"), report],
)
