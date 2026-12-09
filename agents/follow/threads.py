"""inbox/follow — слежение за тредами Mattermost по моей работе (docs/assistant_plan.md, этап 2; пайплайн mm_follow).

Люди обсуждают мою работу, не отмечая меня: «результат проверки !33: sync помогает, но проверка падает ложно…» —
новая информация по единице работы, которая раньше доходила, только если меня отметили. Теперь:
- какие треды: где отвечал чат (@qwen, упоминание — привязка mm.thread.<root>.session) и где есть ссылка на мой
  открытый MR или тикет в работе (поиск MM по ключу тикета / merge_requests/N, раз в chat.follow_discover_min);
  state mm.follow.<root> = {unit, channel, since, last_at, checked};
- новое сообщение в треде (не моё, не бот, не ответ ассистента, без @меня/@qwen — те идут своим путём) — короткий
  ход без инструментов: info — факт по работе → журнал карточки (core/services/units), меняет план → «❗ к тебе»;
  ask — вопрос/просьба ко мне без @ → как упоминание (agents/chat/mention: помогу ли, ответ / правка / к тебе);
  noise — ничего. В тред по info ничего не пишем: слежение даёт прежде всего память;
- снимаю слежение: 7 дней без новых сообщений, работа закрыта (единицы нет в каталоге).
chat.follow: on|off.

Поток: select (обнаружение, снятие закрытых, давно не проверенные первыми) → check: _todo → _classify → _apply.

Правила — в порядке проверки:
* разбираем только чужие сообщения без @меня / @qwen и не разобранные чатом — у тех свой путь, второго хода нет;
* в большом треде-канале — только сообщения со ссылкой на мою работу или моим именем;
* ход — reader без инструментов; не разобран — повтор до FOLLOW_TRIES, потом сообщения просмотрены;
* в тред по info не пишем; ask — тем же путём, что упоминание; сбой ask — «❗ к тебе», вопрос не теряется;
* dry — состояние слежения и карточки не меняются.
"""

from __future__ import annotations

import collections
import datetime as dt
import json
import os
import re
import time

from orchestrator.core.services import units
from orchestrator.agents.shared import prompts
from orchestrator.agents.shared.session import READER, workspace
from orchestrator.agents.shared import inbox
from orchestrator.agents.chat import sessions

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
        return ctx.ledger.get_json(PREFIX + root, {}) or {}
    except ValueError:
        return {}


def _set(ctx, root: str, d: dict) -> None:
    if not ctx.dry_run:
        ctx.ledger.set_state(PREFIX + root, json.dumps(d, ensure_ascii=False) if d else "")


def discover(ctx, index: dict) -> int:
    """Треды со ссылкой на мою работу за последние сутки → слежение. Не чаще chat.follow_discover_min."""
    mm = ctx.services.mattermost
    period = int(ctx.settings.get("chat.follow_discover_min", 10)) * 60
    last = float(ctx.ledger.get_state("mm.follow_discover.at", "0") or 0)
    if time.time() - last < period:
        return 0
    if not ctx.dry_run:
        ctx.ledger.set_state("mm.follow_discover.at", str(time.time()))
    from orchestrator.agents.chat.mm_base import from_daemon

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
            if need not in text and not (key.startswith("mr:") and t["mr"]["id"].rsplit("/", 1)[-1] in text):
                continue
            if from_daemon(text) or not p.get("root_id"):
                continue
            if not _get(ctx, p["root_id"]):
                follow(ctx, p["root_id"], unit, p.get("channel_id", ""))
                n += 1
    return n


def select(ctx, _p):
    """Отслеживаемые треды: давно не проверенные первыми; заодно — обнаружение новых и снятие закрытых."""
    if not on(ctx):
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
        return getattr(mm.me(), "username", "")
    except Exception:  # noqa: BLE001
        return ""


def _owner(ctx, me: str) -> str:
    """«Анатолий Кабаков (@anatoly.kabakov)» — кого модель считает владельцем (иначе «вопрос ко мне» = любой вопрос)."""
    mm = ctx.services.mattermost
    try:
        u = mm.me()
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
        first = (getattr(mm.me(), "first_name", "") or "").lower()
    except Exception:  # noqa: BLE001
        first = ""
    if len(first) >= 4:
        out.append(first[:-1])  # «Анатоли» — Анатолий / Анатолию / Анатолия
    return [m for m in out if m]


def check(ctx, item: dict) -> dict:
    """Новые сообщения треда → info (в карточку) / ask (как упоминание) / noise. → итог со status."""
    mm, root, unit = ctx.services.mattermost, item["root"], item["unit"]
    try:
        posts = mm.thread(root)
    except Exception as e:  # noqa: BLE001
        return {"root": root, "status": "error", "error": type(e).__name__}
    me = _me(ctx)
    state = {k: item[k] for k in ("unit", "channel", "since") if k in item}
    last_at = max([item.get("last_at", 0)] + [p.get("at", 0) for p in posts])
    state.update(last_at=last_at, checked=time.time())  # fails не переносим: новый разбор — с нуля

    todo = _todo(ctx, item, posts, me)
    if not todo:
        _set(ctx, root, state)
        return {"root": root, "status": "quiet", "new": 0}
    data = _classify(ctx, item, posts, todo, me)
    if data is None:
        _set(ctx, root, state)
        return {"root": root, "status": "skipped", "new": len(todo), "skipped": "не разобран"}
    counts = _apply(ctx, item, todo, data)
    _set(ctx, root, state)
    return {"root": root, "status": "checked", "unit": unit, **counts}


def _todo(ctx, item, posts, me: str) -> list[dict]:
    """Новые сообщения к разбору: не мои, не бот, не ответ ассистента, без @меня / @qwen (те идут своим путём),
    не разобранные чатом; в большом треде-канале — только со ссылкой на работу или моим именем; последние N."""
    from orchestrator.core.services.disclosure import is_ai

    trig = str(ctx.settings.get("chat.trigger", "@qwen")).lower()
    todo = [
        p
        for p in posts
        if p.get("at", 0) > item.get("last_at", 0)
        and p.get("author") != me
        and not _BOT.search(str(p.get("author", "")))
        and not is_ai(p.get("text", ""))
        and trig not in p.get("text", "").lower()
        and (not me or f"@{me}".lower() not in p.get("text", "").lower())
        and not inbox.seen(ctx, "chat", p.get("post_id", ""))  # уже разобрал чат (упоминание) — не второй ход
    ]
    if len(posts) > int(ctx.settings.get("chat.follow_big_thread", 40)):
        # тред-канал команды (сотни сообщений): одна ссылка на тикет не делает его тредом работы — берём только
        # сообщения со ссылкой на работу или с моим именем
        marks = _marks(ctx, item["unit"], me)
        todo = [p for p in todo if any(m in p.get("text", "").lower() for m in marks)]
    return todo[-int(ctx.settings.get("chat.follow_posts_per_thread", 5)) :] if todo else []


def _classify(ctx, item, posts, todo, me: str) -> dict | None:
    """Короткий ход reader без инструментов → {items: [{n, kind, fact, change, why}]}. Не разобран — повтор до
    FOLLOW_TRIES (RuntimeError, счётчик fails в state), потом None: сообщения считаем просмотренными."""
    root, unit = item["root"], item["unit"]
    tracedir = os.path.join(os.path.dirname(ctx.ledger.path), "traces")
    thread_txt = "\n".join(
        f"{p.get('author', '?')}: {' '.join(p['text'].split())[:400]}" for p in posts if p not in todo
    )[-3000:]
    new_txt = "\n".join(
        f"#{i} {p.get('author', '?')}: {' '.join(p['text'].split())[:800]}" for i, p in enumerate(todo, 1)
    )
    data, _ = ctx.services.engine.run_json(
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
    if isinstance(data, dict) and "items" in data:
        return data
    # 23.11 тред 18izm6ir: 19 прогонов подряд «не разобран» — модель на одних и тех же сообщениях каждый тик.
    # Повторяем до FOLLOW_TRIES раз, потом сообщения считаем просмотренными (last_at сдвигается)
    fails = int(item.get("fails", 0)) + 1
    if fails < FOLLOW_TRIES:
        _set(ctx, root, {**{k: item[k] for k in item if k != "fails"}, "fails": fails})
        raise RuntimeError(f"mm_follow {root}: ответ не разобран — повторю ({fails}/{FOLLOW_TRIES})")
    ctx.log.warn(f"mm_follow {root}: ответ не разобран {fails} раз — сообщения ({len(todo)}) пропускаю")
    return None


def _apply(ctx, item, todo, data) -> dict:
    """По сообщению: info — факт в карточку работы (меняет план — «❗ к тебе»), ask — как упоминание, noise — ничего;
    в тред по info не пишем. → счётчики по видам."""
    mm, root, unit = ctx.services.mattermost, item["root"], item["unit"]
    counts = {"info": 0, "ask": 0, "noise": 0}
    for n, v in inbox.by_n(data).items():
        if not 1 <= n <= len(todo):
            continue
        p, kind = todo[n - 1], str(v.get("kind") or "noise")
        link = mm.permalink(p["post_id"])
        if kind == "info" and str(v.get("fact") or "").strip():
            fact = " ".join(str(v["fact"]).split())[:240]
            units.event(ctx.ledger, unit, "MM", f"{p.get('author', '?')}: {fact}", link, dry=ctx.dry_run)
            if v.get("change"):
                inbox.to_human(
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
    return counts


def _ask(ctx, p: dict, root: str, item: dict) -> None:
    """Вопрос/просьба ко мне без @ — тем же путём, что упоминание (помогу ли → сессия → решение)."""
    from orchestrator.agents.chat import mention
    from orchestrator.agents.chat.mm_context import thread_block

    if inbox.seen(ctx, "chat", p["post_id"]):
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
        mention.handle(ctx, msg, msg["text"].strip(), thread_block(ctx, msg))
    except Exception as e:  # noqa: BLE001 — вопрос не потерян: к тебе
        inbox.to_human(
            ctx,
            item["unit"],
            "вопрос в треде",
            f"{p.get('author')}: {p.get('text', '')[:120]} (не разобрал: {type(e).__name__})",
            once=f"follow-ask:{p['post_id']}",
        )


def report(ctx, results):
    results = [r for r in results if isinstance(r, dict)]
    s = {k: sum(r.get(k, 0) for r in results) for k in ("info", "ask", "noise")}
    ctx.log.info(
        f"mm_follow готово: тредов {len(results)}, info={s['info']} ask={s['ask']} noise={s['noise']} | "
        + " ".join(f"{k}={v}" for k, v in collections.Counter(r.get("status", "?") for r in results).items())
    )
    return {"threads": len(results), **s}
