"""inbox/act — общее решение по событию входа и исполнители (MM @qwen, упоминания меня, комментарии Jira).

Решения: answer (ответ сейчас) / fix (правка в моём MR — work.execute: сборка, push) / read (работа на чтение —
беги, CI, код: фоновый ход) / task (задача по моему тикету — пайплайн task) / ticket (новый тикет) / human (к тебе) /
ignore. Модель решает в сессии работы; что разрешено — решает код по автору (policy):
- я (owner): всё (на @qwen ответ есть всегда — это решает сам чат, не политика);
- другой: молчать можно; fix — только MR из выбранной сессии и только мой; task — только мой тикет и одна задача
  из упоминаний на тикет; ticket — к тебе (обязательство от моего имени решаю я).
Адаптеры (mm / mention / jira) — откуда событие и куда ответ; сессию открывают они (их тесты подменяют открытие).
"""

from __future__ import annotations

import re

from orchestrator.core.slots import session_chain
from orchestrator.services import units
from orchestrator.agents import prompts, work
from orchestrator.agents.taskctx import engine, lockdir, open_task_session, save_session
from orchestrator.agents.inbox import core, queue

VERDICTS = ("answer", "fix", "fixes", "read", "task", "ticket", "human", "ignore")


def normalize(d: dict) -> dict:
    """Ответ модели → {verdict, reply, task, why}; прежние формы: work + kind fix|read / work + mr → fix."""
    v = str(d.get("verdict") or "").strip()
    if v == "work":
        if d.get("kind") == "fix" or (d.get("mr") and d.get("kind") != "read"):
            v = "fix"
        elif d.get("kind") == "task":
            v = "task"
        else:
            v = "read"
    return {
        "verdict": v if v in VERDICTS else "",
        "reply": str(d.get("reply") or "").strip(),
        "task": str(d.get("task") or "").strip(),
        "why": str(d.get("why") or "").strip(),
        "mr": str(d.get("mr") or "").strip(),
        # fixes: правки по ревью в нескольких моих MR — [{"mr": ссылка, "task"}]; human — что остаётся за мной
        "fixes": [
            {"mr": str(f.get("mr") or "").strip(), "task": str(f.get("task") or "").strip()}
            for f in (d.get("fixes") or [])
            if isinstance(f, dict) and str(f.get("task") or "").strip()
        ],
        "human": str(d.get("human") or "").strip(),
    }


# решение политики → возможность реестра (agents/capabilities): рамки автономии берутся из её записи
CAPABILITY = {"answer": "answer", "read": "background", "fix": "fix", "task": "do", "ticket": "ticket"}


def _row(verdict: str) -> str:
    from orchestrator.agents import capabilities as caps

    return caps.get(CAPABILITY[verdict]).autonomy


def policy(ctx, d: dict, *, owner: bool, mr: dict | None, ticket: str, can_work: bool = True) -> dict:
    """Решение → разрешённое: проверки кодом (мой MR, мой тикет, одна задача на тикет) + рамки автономии
    (core/autonomy: auto / notify — сделать, notify ещё и строкой мне; ask — к тебе; off — ничего).
    Пустой ответ/задание, запрещённое — human с причиной."""
    from orchestrator.core import autonomy

    d = dict(d)
    v = d["verdict"]

    def to_human(why: str) -> dict:
        d.update(verdict="human", why=d.get("why") or why)
        return d

    if (v == "answer" and not d["reply"]) or (v in ("fix", "read", "task", "ticket") and not d["task"]):
        return to_human("модель не дала текста")
    if v in ("fix", "read", "task") and not can_work:
        return to_human("режим «только ответы»")
    if v == "fix" and not (mr and mr.get("mine") is True):  # неизвестно чей — не мой (как check_fix возможности fix)
        return to_human("правка вне моего MR")
    if v == "task":
        if not ticket or not mine_ticket(ctx, ticket):
            return to_human("задача не по моему тикету")
        if not owner and task_busy(ctx, ticket):
            return to_human(f"по {ticket} уже стоит задача из упоминания")
    if v in CAPABILITY:
        row = _row(v)
        m = autonomy.mode(ctx, row, owner)
        if m == "off":
            d.update(verdict="ignore")
        elif m == "ask":
            return to_human(f"по рамкам автономии решаешь ты ({row}): {(d['task'] or d['reply'])[:100]}")
        elif m == "notify":
            d["notify"] = True
    return d


def mine_ticket(ctx, key: str) -> bool:
    jira = ctx.services.jira
    try:
        return bool(jira.search(f"key = {key} AND assignee = currentUser()", limit=1))
    except Exception:  # noqa: BLE001
        return False


TASK_KIND = "task.run"


def task_busy(ctx, ticket: str) -> bool:
    """По тикету уже стоит/идёт задача task.run (любая — моя или из упоминания)."""
    return any(
        w["kind"] == TASK_KIND and w["key"].startswith(f"{ticket}#")
        for st in ("queued", "running")
        for w in ctx.ledger.work_items(st)
    )


def work_prompt(prefix: str, label: str, mr: dict | None, tasks: str, repo, ctx=None, sid: str = "", sent=None) -> str:
    """Ход работы (тот же, что для комментариев Jira): правка в чекауте MR или работа на чтение.
    ctx и sid — правила правки в сессию один раз, дальше ссылкой (28.11, ревью сессий: «Правила правки по ревью»
    целиком в каждом ходе); sent — список, куда дописать ушедшие целиком (для prompts.mark_sent после хода)."""
    if repo is None:
        where = prompts.text("jira_comments.work_read")
    else:
        if ctx is not None:
            rules, kinds = prompts.rules(ctx, sid, "gitlab_comments.fix_rules", "Правила правки по ревью")
            rules = rules.rstrip("\n")
            if sent is not None:
                sent.extend(kinds)
        else:
            rules = prompts.render("gitlab_comments.fix_rules")
        where = prompts.render("jira_comments.work_mr", mr=mr["id"], repo=repo, rules=rules)
    return prefix + prompts.render("jira_comments.work", ticket=label, where=where, tasks=tasks)


def done_text(d: dict, mr: dict | None, sha: str, link) -> str:
    """«Сделал: …» + коммит со ссылкой на MR (link(short, url) — формат ссылки источника) + итог анализа."""
    text = f"Сделал: {d['summary'].rstrip('.')}."
    if mr and sha:
        text += f" Коммит `{sha}` в {link(mr['id'].rsplit('/', 1)[-1], mr.get('web_url', ''))}."
    if d.get("result"):
        text += "\n\n" + d["result"].strip()
    return text


def md_link(short: str, url: str) -> str:
    return f"[{short}]({url})" if url else short


def jira_link(short: str, url: str) -> str:
    return f"[{short}|{url}]" if url else short


# --- исполнитель fix / read: очередь work -------------------------------------------------------------------
# Одно задание — один ход работы в сессии (правка в одном MR или работа на чтение) по нескольким пунктам; у
# каждого пункта свой адрес ответа: тред MM (упоминание, @qwen), тред MR (@qwen в GitLab), комментарий Jira.
WORK_KIND = "act.work"
MR_KEYS = ("id", "project", "branch", "target", "title", "web_url", "mine", "sha")


def to_mm(msg: dict) -> dict:
    return {"mm": {k: msg.get(k) for k in ("post_id", "channel_id", "root_id", "author", "text")}}


def to_gl(mr_id: str, thread: str) -> dict:
    return {"gl": {"mr": mr_id, "thread": thread}}


def to_jira(key: str, c: dict) -> dict:
    return {
        "jira": {
            "key": key,
            **{k: c.get(k) for k in ("id", "author", "login", "mine")},
            "body": (c.get("body") or "")[:300],
        }
    }


def queue_work(
    ctx,
    key: str,
    items: list[dict],
    *,
    skey: str,
    ticket: str = "",
    mr: dict | None = None,
    engine_name: str = "chat",
    label: str = "",
):
    """Задание в очередь work. items: [{"n", "task", "to": to_mm(...) | to_gl(...) | to_jira(...)}]; mr — правка
    в этом MR (иначе работа на чтение)."""
    return queue.enqueue(
        ctx,
        WORK_KIND,
        key,
        {
            "skey": skey,
            "ticket": ticket,
            "engine": engine_name,
            "label": label or ticket or (mr or {}).get("id", ""),
            "mr": {k: mr[k] for k in MR_KEYS if k in mr} if mr else None,
            "items": [{"n": int(it["n"]), "task": it["task"], "to": it["to"]} for it in items],
        },
    )


def open_session(ctx, eng, skey: str, ticket: str, mr: dict | None) -> tuple[str, str]:
    """Сессия работы для хода: задача / MR — open_task_session (тёплая — дельта, холодная — восстановление
    контекста), иначе — сессия треда как есть. → (sid, префикс промпта)."""
    if mr or ticket:
        return open_task_session(ctx, skey, ticket, mr, "act-ctx", eng=eng)
    return ctx.ledger.get_state(skey, "") or "", ""


def with_label(text: str, label: str) -> str:
    """Ответ из сессии работы — с меткой «по какой работе» в конце: ошибку выбора сессии видно сразу."""
    return f"{text}\n\n_(по {label})_" if label and text and f"(по {label})" not in text else text


def thread_link(ctx, msg: dict) -> str:
    """«[автор в треде](permalink)» — ссылка на сообщение MM для отчётов мне."""
    mm = ctx.services.mattermost
    url = mm.permalink(msg["post_id"]) if msg.get("post_id") else ""
    who = msg.get("author") or "?"  # ключ есть, значение None — «[None в треде]» (ревью 26.11)
    return f"[{who} в треде]({url})" if url else f"{who} в треде"


def _who(to: dict) -> str:
    v = next(iter(to.values()))
    return v.get("author") or v.get("login") or "владельца"


# Итог работы — черновик для меня, а не ответ автору: модель сама пишет, что ждёт OK перед публикацией.
_DRAFT = re.compile(
    r"не (?:опубликовал|публиковал)[^.\n]{0,60}\bOK\b|жду (?:твоего |вашего )?OK|нужен (?:твой |ваш )?OK|черновик (?:ответа|комментария)"
    r"|текст (?:ответа )?ниже|текст для комментария[^.\n]{0,40}подготовлен",
    re.I,
)


def _draft_to_owner(ctx, to: dict, text: str, mr: dict | None) -> None:
    """Черновик — целиком мне в личку MM, строкой «к тебе» — в канал; автору ничего не публикуем.

    26.11 ADAS-51624: модель написала итог как черновик («в Jira не публиковал (нужен твой OK), текст ответа ниже»),
    а _reply опубликовал его Даниилу как ответ — комментарий, противоречащий сам себе."""
    if "jira" in to:
        where = f"Jira {to['jira']['key']}"
    elif "gl" in to:
        where = f"тред {to['gl']['mr']}"
    else:
        where = "тред MM"
    mm = ctx.services.mattermost
    ctx.effect(
        "draft to owner",
        where,
        lambda: mm.post("self", f"📝 черновик ответа ({where}) — автору не отправлял, нужен твой OK:\n\n{text}"),
        audit="act.work.draft",
        detail=text[:80],
    )
    _to_human(ctx, to, "черновик ответа", "модель просит OK перед публикацией — текст в личке MM", mr)


def _reply(ctx, to: dict, d: dict, mr: dict | None, sha: str) -> None:
    """Итог пункта по адресу: «Сделал: …» + коммит в формате ссылок источника. Черновик (модель ждёт OK) — мне."""
    draft = done_text(d, mr, sha, md_link)
    if _DRAFT.search(draft):
        _draft_to_owner(ctx, to, draft, mr)
        return
    if "jira" in to:
        from orchestrator.agents.inbox.jira import _answer

        j = to["jira"]
        _answer(ctx, j["key"], j, done_text(d, mr, sha, jira_link))
    elif "gl" in to:
        from orchestrator.agents.inbox import status

        g = to["gl"]  # «взял правку» в треде MR правится на итог, 👀 → ✅ (inbox/status)
        status.finish_gl(ctx, g["mr"], g["thread"], done_text(d, mr, sha, md_link))
    else:
        from orchestrator.agents.inbox import status

        status.finish(ctx, to["mm"], done_text(d, mr, sha, md_link))  # «Взял в работу» снят, итог — новым, ✅


def _say(ctx, to: dict, text: str) -> None:
    """Текст по адресу просьбы (тикет / тред MR / тред MM) — тем же путём, что «Сделал: …»."""
    if "jira" in to:
        from orchestrator.agents.inbox.jira import _answer

        _answer(ctx, to["jira"]["key"], to["jira"], text)
    elif "gl" in to:
        gl, g = ctx.services.gitlab, to["gl"]
        ctx.effect(
            "gitlab_chat reply",
            f"{g['mr']}#{g['thread']}",
            lambda: gl.reply_thread(g["mr"], g["thread"], text + "\n\n" + getattr(gl, "AGENT_MARK", ""), role="chat"),
            audit="gitlab_chat.reply",
            detail=text[:60],
        )
    else:
        from orchestrator.agents.inbox.mm_base import _send

        _send(ctx, to["mm"], text)


CI_FOLLOW = "ci.follow."  # MR → {sha, to, at, told}: просившему — итог CI по запушенной правке
_CI_RUNNING = {"running", "pending", "created", "preparing", "scheduled", "waiting_for_resource", "none", ""}


def remember_ci(ctx, mr: dict, sha: str, to: dict) -> None:
    """Правку по просьбе запушили — просивший узнает, чем кончился CI (27.11 lmb!195: «жду dataset_check» — и
    тишина: корпус упал, Даниил не узнал)."""
    import json
    import time

    if mr and sha and to and not ctx.dry_run and hasattr(ctx.ledger, "set_state"):
        ctx.ledger.set_state(CI_FOLLOW + mr["id"], json.dumps({"sha": sha, "to": to, "at": time.time(), "told": ""}))


def _ci_followup(ctx, ev) -> str:
    """mr.pipeline: CI MR, по которому просивший ждёт итога, закончился → ответ в его тред: зелёный / что упало.
    Красный — один раз на коммит, ожидание остаётся (после починки придёт «зелёный»); зелёный — ожидание снято."""
    import json
    import time

    mr = (ev.get("payload") or {}).get("mr") or {}
    key = CI_FOLLOW + mr.get("id", "")
    f = ctx.ledger.get_json(key, None) if mr.get("id") else None
    if not f:
        return ""
    if time.time() - float(f.get("at") or 0) > 3 * 86400:  # давно — не напоминаем
        ctx.ledger.del_state(key)
        return ""
    gl = ctx.services.gitlab
    ci = gl.ci(mr["id"])
    status, failed = ci.get("status", ""), ci.get("failed") or []
    if status in _CI_RUNNING:
        return ""
    if status == "manual" and not failed:  # manual — ещё идут джобы DAG? ждём
        if any(j.get("status") in _CI_RUNNING for j in gl.jobs(mr["id"])):
            return ""
    head = (mr.get("sha") or f["sha"])[:9]
    link = f"{mr['web_url']}/pipelines" if mr.get("web_url") else ""
    ours = "" if head.startswith(f["sha"][:9]) else f" (ветка ушла дальше моей правки `{f['sha'][:9]}`)"
    if failed or status in ("failed", "canceled"):
        if f.get("told") == head:
            return ""
        what = ", ".join(failed) or status
        text = f"CI на `{head}`{ours} красный: {what}" + (f" — [пайплайн]({link})" if link else "")
        text += ". Разбираюсь; сам флаги и тесты из запроса не откатываю — если чинить нечем, скажу."
        if not ctx.dry_run:
            _say(ctx, f["to"], text)
            ctx.ledger.set_state(key, json.dumps({**f, "told": head}))
        return f"CI красный — сказал просившему ({what})"
    if status in ("success", "manual", "skipped"):
        text = f"CI на `{head}`{ours} зелёный" + (f" — [пайплайн]({link})" if link else "") + "."
        if not ctx.dry_run:
            _say(ctx, f["to"], text)
            ctx.ledger.del_state(key)
        return "CI зелёный — сказал просившему"
    return ""


def _to_human(ctx, to: dict, task: str, why: str, mr: dict | None) -> None:
    if "jira" in to:
        from orchestrator.agents.inbox.jira import _human

        j = to["jira"]
        _human(ctx, j["key"], j, {"why": why or task})
        return
    if "gl" in to:
        link = f"[тред {to['gl']['mr']}]({(mr or {}).get('web_url', '')})"
        tag = f"{to['gl']['mr']}#{to['gl']['thread']}"
    else:
        link, tag = thread_link(ctx, to["mm"]), to["mm"].get("post_id", "")
    core.to_human(ctx, "просьба", link, f"{task[:100]} — {why}", once=f"act-work:{tag}:{task[:40]}")
    # в исходный тред — тоже: там висит «Взял… отпишусь, как запушу» (20.11 navigation!418 — провал был виден
    # только мне, тред молчал)
    if core.seen(ctx, "act_fail", f"{tag}:{task[:40]}"):
        return
    text = f"Не получилось: {task[:120].rstrip('.')} — {why[:200]}. Передал Анатолию."
    try:
        if "gl" in to:
            from orchestrator.agents.inbox import status

            g = to["gl"]  # «взял» → «Не получилось», 👀 → ❌
            status.finish_gl(ctx, g["mr"], g["thread"], text, ok=False)
        elif "mm" in to:
            from orchestrator.agents.inbox import status

            status.finish(ctx, to["mm"], text, ok=False)  # «Взял в работу» снят, «Не получилось» — новым, ❌
    except Exception as e:  # noqa: BLE001 — строка мне уже ушла
        ctx.log.warn(f"act: в исходный тред не написал ({type(e).__name__}: {e})"[:200])
    core.mark(ctx, "act_fail", f"{tag}:{task[:40]}")


def _env_fail(why: str) -> bool:
    """Отказ среды, не задачи: права на каталог (05.12 tsr!82 — Claude Code бил Edit через симлинк в /data),
    conan без профиля, полный диск, нет чекаута. Такую причину чинят вне задачи — «Не получилось» в тред
    писать рано, очередь повторит после починки."""
    return bool(
        re.search(
            r"(?i)вне разрешённых каталогов|outside the allowed working directories|permission denied|"
            r"default build profile|No space left on device|нет чекаута",
            why or "",
        )
    )


@queue.handler(WORK_KIND)
def run_work(ctx, p) -> dict:
    """Задание fix / read: ход работы в сессии, где его решили (work.execute: правка → сборка → push, или
    чтение) → по каждому пункту «Сделал: …» по его адресу, не легло — «❗ к тебе». Сорвался ход — исключение
    (очередь повторит). Под локом цепочки сессии (порядок «сессия → репа»)."""
    mr, ticket, skey, items = p.get("mr"), p.get("ticket", ""), p["skey"], p["items"]
    # замечание к MR наката — правка в исходном MR задачи, перенос коммитом в ветку MR наката (care/ride_port)
    from orchestrator.agents.care.ride import ride_port

    ride_mr, src = None, ride_port.source_of(ctx, mr)
    if src:
        ride_mr, mr = mr, src
    queued = (mr or {}).get("sha", "")  # head на момент постановки — для «уже сделано предыдущим ходом»
    if mr:
        # head на момент постановки устарел (свой пуш прошлым ходом) — дальше всё по текущему MR
        now = ctx.services.gitlab.get_mr(mr["id"]) or {}
        if now.get("sha") and now["sha"] != mr.get("sha"):
            mr = {**mr, "sha": now["sha"]}
    before = (mr or {}).get("sha", "")
    if mr and not ctx.dry_run and hasattr(ctx.ledger, "set_state"):
        ctx.ledger.set_state(f"land.infra.{mr['id']}", "")  # причина красной — только этой посадки
    eng = engine(ctx, p.get("engine") or "chat")
    tasks = "\n".join(f"#{it['n']} {it['task']}" for it in items)
    who = sorted({_who(it["to"]) for it in items})
    with session_chain(skey, lockdir(ctx)):
        sid, prefix = open_session(ctx, eng, skey, ticket, mr)

        def message_for(done):
            return "fix: " + "; ".join(d["summary"] for d in done.values())[:200] + f" (по просьбе {', '.join(who)})"

        sent: list[str] = []
        done, skipped, sha, pushed, sid, bad = work.execute(
            ctx,
            eng,
            sid,
            mr,
            lambda repo, sid0=sid: work_prompt(prefix, p.get("label") or ticket, mr, tasks, repo, ctx, sid0, sent),
            "actwork",
            message_for,
            ns=[it["n"] for it in items],
        )
        if sid and not ctx.dry_run:
            save_session(ctx, skey, sid, "actwork", eng)
            prompts.mark_sent(ctx, sid, sent)
    if bad:
        raise RuntimeError(f"{p.get('label') or skey}: ход работы не разобран — повторю")
    if mr and done and not pushed and not ctx.dry_run:
        # 23.11 adas-spec!163: одну и ту же доработку поставили в очередь дважды (упоминание меня в треде и моя
        # команда @qwen); первый ход запушил e3802f4, второй нашёл всё сделанным, отчитался «addressed» без правок —
        # и ушло «к тебе: не сделал». Ветка ушла вперёд с постановки — значит, сделано там: «уже в <sha>».
        gl = ctx.services.gitlab
        now = (gl.get_mr(mr["id"]) or {}).get("sha", "")
        if queued and now and now != queued:
            sha, pushed = now, True
            ctx.log.info(f"{mr['id']}: правок нет — уже в ветке ({queued[:8]} → {now[:8]})")
            # коротко: подробный отчёт уже ушёл от первого хода (тред общий — не раздуваем, 23.11 замечание Тимура)
            done = {n: {**d, "summary": "уже сделано предыдущим ходом", "result": ""} for n, d in done.items()}
    out = {"done": 0, "human": 0, "sha": sha}
    if ride_mr and pushed and sha and not ctx.dry_run:
        why = ride_port.port(ctx, ride_mr, before, sha)
        short = ride_mr["id"].rsplit("/", 1)[-1]
        if why:
            ctx.report(
                mr, f"❗ к тебе: правку {sha[:9]} не перенёс в MR наката {short}: {why}", once=f"ride_port:{sha}"
            )
        else:
            ctx.report(mr, f"правка по замечанию к {short} — здесь ({sha[:9]}), перенёс в ветку MR наката")
        out["ported"] = not why
    unit = units.unit(mr, ticket)
    answered_jira = []
    env = []  # пункты, отбитые средой (не моделью) — см. _env_fail
    for it in items:
        n = it["n"]
        clean = mr and pushed is None and n in done  # дерево не менялось: описание MR, ответ — не «правка не легла»
        if n in done and (not mr or pushed or clean):
            d = (
                {**done[n], "summary": f"{done[n]['summary'].rstrip('.')} (в коде ничего не менял)"}
                if clean
                else done[n]
            )
            _reply(ctx, it["to"], d, mr, "" if clean else sha)
            if done[n].get("left"):  # сделано частично: несделанное — и владельцу
                link = thread_link(ctx, it["to"]["mm"]) if "mm" in it["to"] else (mr or {}).get("web_url", "")
                core.to_human(
                    ctx,
                    "просьба",
                    link,
                    f"{it['task'][:100]} — не сделано: {done[n]['left'][:300]}",
                    once=f"act-partial:{n}:{it['task'][:40]}",
                )
            if mr and pushed and sha:
                remember_ci(ctx, mr, sha, it["to"])
            if "jira" in it["to"]:
                answered_jira.append(it["to"]["jira"])
            units.event(
                ctx.ledger,
                unit,
                "правка" if mr else "разбор",
                f"по просьбе {_who(it['to'])}: {done[n]['summary'][:120]}" + (f" (коммит {sha[:9]})" if sha else ""),
                (mr or {}).get("web_url", ""),
                dry=ctx.dry_run,
            )
            out["done"] += 1
        else:
            why = skipped.get(n) or ("правка не легла (сборка/проверки)" if n in done else "не сделал")
            if mr and n in done:  # красная сборка по отказу среды (work.land сохраняет причину) — не провал задачи
                why = getattr(ctx.ledger, "get_state", lambda k, d="": d)(f"land.infra.{mr['id']}", "") or why
            if _env_fail(why):  # 05.12 tsr!82: симлинк-права / conan-профиль / ENOSPC — не провал задачи
                ctx.log.info(f"#{n}: отказ среды — {why[:120]}")
                env.append((n, why))
                continue
            _to_human(ctx, it["to"], it["task"], why, mr)
            out["human"] += 1
        ctx.ledger.audit(
            "act.work",
            unit or skey,
            "dry" if ctx.dry_run else "ok",
            f"#{n} {'done' if n in done else 'human'} {it['task'][:60]}",
            run_id=ctx.run_id,
        )
    if env:
        # 05.12 tsr!82: права на чекаут / conan-профиль / ENOSPC — задача не провалена, среда не готова.
        # Строка очереди возвращается в queued (run_one откатывает attempt), «Не получилось» в тред не идёт;
        # сделанные пункты (уже в ветке) в остаток не попадают — повтор доведёт остальное.
        import json as _json

        from orchestrator.core.errors import EnvFailure

        rest = [it for it in items if it["n"] in {n for n, _ in env}]
        raise EnvFailure(f"среда не готова: {env[0][1][:160]} |остаток|{_json.dumps(rest, ensure_ascii=False)}")
    if answered_jira:  # одна строка мне на тикет — со ссылками на комментарии (как у триажа jira_comments)
        from orchestrator.agents.inbox.jira import _url

        key = answered_jira[0]["key"]
        links = ", ".join(
            f"[{j.get('author') or j.get('login', '')}]({_url(key)}?focusedCommentId={j['id']})" for j in answered_jira
        )
        ctx.report({"id": key, "web_url": _url(key)}, f"ответил на комментарии: {links}")
    return out


from orchestrator.core import events as _events  # noqa: E402

_events.on("mr.pipeline")(_ci_followup)
