"""Чат MM — блок действий модели и их исполнители (тикет, задача, правка, пауза, пины наката, фон). Разрез mm.py по задачам — 27.11, ревью."""

from __future__ import annotations

import json
import os
import re

from orchestrator.services import identity, units
from orchestrator.agents import prompts
from orchestrator.agents.taskctx import READER

from orchestrator.agents.inbox import core, queue
from orchestrator.agents.inbox.act import TASK_KIND
from orchestrator.agents.inbox.mm_base import (  # noqa: F401
    WORK_KIND,
    _reply,
    _send,
    _short,
    root_of,
    thread_key,
)
from orchestrator.agents.inbox.mm_context import (  # noqa: F401
    _ride_branch,
)

_ACT_BLOCK = re.compile(r"```json\s*(\{.*?\})\s*```", re.S)


MAX_ACTIONS = 3


# Обратная косая без допустимого JSON-продолжения — буквальная. \b и \f тоже: в ответе модели это \brief / \file
# Doxygen, а не backspace. 02.12 adas-aw: «заведи задачу …doxygen» — модель вписала «\brief + \param»,
# json.loads упал на \p, блок отбросили, в тред ушло «заведу задачу» без задачи.
# Команды Doxygen, которые начинаются с допустимой escape-буквы (\return — не «\r» + «eturn»): в резервном разборе —
# буквально. Одиночные \n \t \r — по-прежнему перенос и табуляция.
_DOXY = "return|returns|retval|ref|remark|remarks|note|namespace|throw|throws|tparam|todo|test"
_ESCAPE = re.compile(rf'\\(?:((?:{_DOXY})\b)|(["\\/nrt]|u[0-9a-fA-F]{{4}})|)')


def _loads_lenient(raw: str):
    r"""json.loads; не разобрался — ещё раз с буквальными обратными косыми (\brief, \param, пути Windows)."""
    try:
        return json.loads(raw)
    except ValueError:
        return json.loads(_ESCAPE.sub(lambda m: m.group(0) if m.group(2) else "\\\\" + (m.group(1) or ""), raw))


def actions(text: str) -> tuple[str, list[dict], bool]:
    """Ответ модели → (текст человеку, действия по порядку, блок битый).
    Действия — последний блок ```json {"actions": [{"ticket": …}, {"do": "KEY"|"new"}, {"background": …}]}```
    в конце ответа: текст остаётся текстом (длинный markdown в JSON-строке qwen ломает), JSON — только короткие
    действия. Несколько в одном ходе — составные просьбы («заведи и сделай»)."""
    from orchestrator.agents import capabilities as caps

    keys = caps.names("mm")
    for m in reversed(list(_ACT_BLOCK.finditer(text))):
        rest = (text[: m.start()] + text[m.end() :]).strip()
        try:
            data = _loads_lenient(m.group(1))
        except ValueError:
            if '"actions"' in m.group(1):
                return rest, [], True
            continue
        if not isinstance(data, dict) or "actions" not in data:
            continue
        acts = []
        for a in data.get("actions") or []:
            k = next((k for k in keys if isinstance(a, dict) and str(a.get(k) or "").strip()), "")
            if k:
                act = {k: " ".join(str(a[k]).split())}
                if k == "do" and a.get("change"):  # просьба меняет задачу — новый план, а не продолжение
                    act["change"] = True
                acts.append(act)
        return rest, acts[:MAX_ACTIONS], False
    return text, [], False


def _run_actions(
    ctx, msg, query: str, text: str, acts: list[dict], tgt: dict | None = None, said: str | None = None
) -> dict:
    """Действия по порядку через реестр возможностей (agents/capabilities: проверки — в коде, рамки автономии), потом текст в
    тред. «do: new» — ключ тикета, заведённого этим же блоком. Сбой до первого сделанного — исключение (повтор хода
    через chat_attempts); после — ошибка в тред, сделанное не повторяется."""
    from orchestrator.agents import capabilities as caps

    out = {"post": msg["post_id"], "actions": []}
    new = ""
    takes_new = any(str(a.get("do", "")).lower() == "new" for a in acts)
    for a in acts:
        k, v = next(iter(a.items()))
        call = caps.Call(
            arg=v,
            owner=True,
            msg=msg,
            tgt=tgt or {},
            query=query,
            new=new,
            out=out,
            change=bool(a.get("change")),
            said=text if said is None else said,
            takes_new=takes_new,
        )
        mode, why = caps.can(ctx, k, call, "mm")
        if mode in ("ask", "off"):  # рамки автономии: это действие решаешь ты сам
            _send(ctx, msg, f"не делаю «{k}»: {why}")
            out["actions"].append({k: {"refused": "autonomy"}})
            continue
        if mode == "no":
            _send(ctx, msg, f"не делаю «{k}»: {why}")
            out["actions"].append({k: {"refused": why}})
            continue
        try:
            r = caps.run(ctx, k, call, "mm")
            new = r.get("ticket") or new
        except Exception as e:
            if not out["actions"]:
                raise
            ctx.log.warn(f"chat {msg['post_id']}: действие {k} не прошло — {type(e).__name__}: {e}"[:300])
            _send(ctx, msg, f"не получилось ({k}: {_short(v, 60)}): {type(e).__name__}: {_short(str(e), 160)}")
            r = {"error": str(e)[:200]}
        out["actions"].append({k: r})
        out.update({x: y for x, y in r.items() if x != "post"})  # прежняя форма итога: ticket / queued / task
    if text:
        out["chars"] = _reply(ctx, msg, text)
    core.mark(ctx, "chat", msg["post_id"])
    return out


def _do(ctx, c) -> dict:
    """«do»: задача Jira в работу; «new» — тикет, заведённый этим же блоком."""
    key = c.new if c.arg.lower() == "new" else c.arg
    if key:
        return _take_task(ctx, c.msg, key, change=c.change, said=c.said)
    if ctx.dry_run and "draft" in c.out:  # dry: тикет — черновик, ключа нет; живьём взяли бы его
        ctx.log.info(f"[dry] would take new ticket «{c.out['draft'][:60]}» в работу")
        return {"dry_take": "new"}
    _send(ctx, c.msg, "не беру: тикет этим ходом не заведён — не знаю, какую задачу")
    return {"refused": c.arg}


# 23.11 appware!376: «Снял паузу — задача снова в работе демона» — ход чата ничего не вызвал (инструмента паузы не
# было), пауза осталась. Чат сам состояние оркестратора не меняет: заявление о сделанном без блока actions — ложное
_CLAIM = re.compile(
    r"(?:^|[\s(«—–-])(?:снял|сняла|поставил|поставила|закрыл|закрыла|смержил|влил|запушил|перезапустил|"
    r"возобновил|запустил|отменил|удалил|перевёл|перевел|принял|отклонил)\b[^.\n]{0,60}?"
    r"(?:пауз|задач|тикет|MR|мр|!\d|очеред|работ|ветк|пайплайн|урок|ревью|[A-Z][A-Z0-9]+-\d)",
    re.I,
)


UNBACKED_NOTE = (
    "⚠️ _в этом ходе действий не выполнялось — то, что ниже названо сделанным, не сделано; попроси явно_\n\n"
)


def unbacked_claim(text: str) -> bool:
    """Ответ без действий заявляет сделанное над оркестратором/GitLab (снял паузу, закрыл тикет…)."""
    return bool(_CLAIM.search(text or ""))


_URL = re.compile(r"https?://[^\s)\]>|\"']+")


def _source_block(ctx, msg) -> str:
    """Раздел «Источник» в описание тикета — кодом, не пересказом модели: ссылка на тред и все ссылки из его постов.
    02.12 ADAS-55753: модель выбросила из пересказа «📎 Флеймграфы и трейсы perf: [Confluence]» — сессию треда задаче
    не отдают, описание — единственный мост, и задача искала флеймграфы «в Jira и бэгах». MM недоступен — без раздела.
    """
    mm = ctx.services.mattermost
    try:
        posts = mm.thread(msg["post_id"])
        link = mm.permalink(msg.get("root_id") or msg["post_id"])
    except Exception as e:  # noqa: BLE001 — тикет важнее раздела ссылок
        ctx.log.warn(f"chat {msg['post_id']}: ссылки треда для тикета не собраны ({type(e).__name__})")
        return ""
    urls = list(dict.fromkeys(u.rstrip(".,;:") for p in posts for u in _URL.findall(p.get("text") or "")))
    lines = ["", "", "## Источник"] + ([f"* Тред: {link}"] if link else [])
    lines += [f"* {u}" for u in urls[:40]]
    return "\n".join(lines) if link or urls else ""


def _make_ticket(ctx, msg, query: str) -> dict:
    """Тред → тикет на меня; сессия треда — сессия задачи; в тред ссылка."""
    root = os.path.expanduser(ctx.settings.get("chat.root", "~") or "~")
    tracedir = os.path.join(os.path.dirname(ctx.ledger.path), "traces")
    skey = thread_key(msg)
    resume = ctx.ledger.get_state(skey, "") or ""
    data, sid = ctx.services.opencode.run_json(
        prompts.render("inbox.ticket_from_thread", query=query),
        cwd=root,
        resume=resume,
        agent=READER,
        stream_path=os.path.join(tracedir, f"oc-ticket-{ctx.run_id}.jsonl"),
    )
    sid = sid or resume
    if sid and not ctx.dry_run:
        ctx.ledger.set_state(skey, sid)
    data = data if isinstance(data, dict) else {}
    summary = " ".join(str(data.get("summary") or "").split())[:200]
    description = str(data.get("description") or "").strip()[:20000]
    if not summary:  # сбой хода — через inbox.chat_attempts: ответ в тред, повтор, потом пометка
        raise RuntimeError("пересказ треда для тикета не разобран (нет summary в JSON)")
    description = (description + _source_block(ctx, msg)).strip()
    project = ctx.settings.get("inbox.ticket_project", "ADAS") or "ADAS"
    itype = ctx.settings.get("inbox.ticket_type", "Task") or "Task"
    if ctx.dry_run:
        dest = os.path.join(tracedir, f"oc-ticket-{ctx.run_id}.md")
        os.makedirs(tracedir, exist_ok=True)
        with open(dest, "w", encoding="utf-8") as f:
            f.write(f"{project} / {itype}\n# {summary}\n\n{description}\n")
        ctx.log.info(f"[dry] would create jira {project}/{itype} «{summary}» — черновик → {dest}")
        return {"post": msg["post_id"], "draft": summary}
    jira = ctx.services.jira
    extra = ctx.settings.get("inbox.ticket_fields", {}) or {}  # обязательные поля проекта (ADAS: Team)
    if extra:
        key = jira.create(project, itype, summary, description, extra=extra)
    else:
        key = jira.create(project, itype, summary, description)
    if not key:
        raise RuntimeError("Jira не вернула ключ тикета")
    core.mark(ctx, "chat", msg["post_id"])  # тикет заведён — повтор не должен завести второй
    ctx.ledger.audit("inbox.ticket", key, "ok", f"{msg['post_id']} {summary[:60]}", run_id=ctx.run_id)
    assigned = ""
    try:
        jira.assign(key, identity.login())
        assigned = "на тебя"
    except Exception as e:  # noqa: BLE001 — тикет есть, назначение вторично
        ctx.log.warn(f"{key}: не назначился ({type(e).__name__}: {e})"[:200])
    # сессию треда задаче НЕ отдаём: задача стартует со своей сессии, контекст треда — в описании тикета (пересказ
    # уже сделан этим ходом). Аудит сессий 21.11: план ADAS-54796 стартовал со 172 тыс. токенов истории треда
    # (петли 13.11), реализация — с 211 тыс.
    url = f"{identity.jira_url().rstrip('/')}/browse/{key}"
    text = f"Завёл задачу [{key}]({url}) {assigned or '(назначь на себя — не назначилась)'}: {summary}"
    _send(ctx, msg, text)
    return {"post": msg["post_id"], "ticket": key}


def _take_wait(ctx, msg, what: str, tgt: dict, add: bool, new: str = "") -> dict:
    """«ждём …» — пререквизит задачи разговора (care/open_items: тип по тексту — MR, релиз, пакет, заезд, ответ);
    «дождались …» — закрыть подходящий (или единственный открытый) и, если больше нечего ждать, продолжить задачу."""
    from orchestrator.agents.care.tickets import open_items as OI

    unit = new or tgt.get("ticket") or (units.unit(tgt["mr"]) if tgt.get("mr") else "")
    if not unit:
        _send(ctx, msg, "не понял, к какой задаче — назови её (ADAS-N) или MR")
        return {"refused": what}
    if add:
        rows = OI.from_needs(ctx, unit, what, source="chat")
        if rows:
            _send(ctx, msg, f"записал в {unit}: ждём — " + "; ".join(r["what"] for r in rows))
        else:
            _send(ctx, msg, f"в {unit} это уже ждём")
        return {"unit": unit, "added": len(rows)}
    opened = OI.open_list(ctx.ledger, unit, OI.OTHERS)
    words = {w for w in what.lower().split() if len(w) > 3}
    hit = [p for p in opened if p["ref"].lower() in what.lower() or words & set(p["what"].lower().split())]
    hit = hit or (opened if len(opened) == 1 else [])
    if not hit:
        _send(ctx, msg, f"в {unit} не нашёл, что закрыть: ждём — " + ("; ".join(p["what"] for p in opened) or "ничего"))
        return {"unit": unit, "closed": 0}
    for p in hit:
        OI.close(ctx, unit, p["id"], f"по твоей отметке: {what[:80]}")
    resumed = OI.maybe_resume(ctx, unit, [p["what"] for p in hit])
    text = f"отметил в {unit}: дождались — " + "; ".join(p["what"] for p in hit)
    if resumed:
        text += " — продолжение задачи в очереди"
    _send(ctx, msg, text)
    return {"unit": unit, "closed": len(hit), "resumed": resumed}


def _fix_mr(ctx, msg, what: str, tgt: dict) -> dict | None:
    """Разговор о задаче, а правка — в MR: MR из текста правки / сообщения («в !182») среди моих MR, иначе
    единственный открытый MR задачи (11:44: «доделай ADAS-52713» → правка в !182 отклонена «не понял, в каком MR»)."""
    from orchestrator.agents.inbox import sessions

    try:
        _, index = sessions.catalog(ctx)
    except Exception:  # noqa: BLE001
        return None
    key = ""
    for text in (what, msg.get("text", "")):  # сначала текст правки (там MR), потом сообщение (там часто тикет)
        key = sessions.match(index, text)
        if key.startswith("mr:"):
            return index[key]["mr"]
    ticket = tgt.get("ticket") or (index.get(key) or {}).get("ticket", "")
    mrs = [v["mr"] for k, v in index.items() if k.startswith("mr:") and ticket and v.get("ticket") == ticket]
    return mrs[0] if len(mrs) == 1 else None


def _take_hold(ctx, msg, what: str, tgt: dict, on: bool) -> dict:
    """«pause» / «resume»: пауза на мой MR — gitlab-comments и fix-pipeline его не трогают, пока не сниму.
    MR — из текста (!N, ссылка) среди моих, иначе MR разговора / единственный MR задачи."""
    from orchestrator.agents.inbox import hold

    mr = _fix_mr(ctx, msg, what, {}) if re.search(r"![0-9]+|merge_requests/[0-9]+", what) else None
    mr = mr or tgt.get("mr") or _fix_mr(ctx, msg, what, tgt)
    if not (mr and mr.get("mine") is True):
        _send(ctx, msg, "не понял, какой мой MR " + ("поставить на паузу" if on else "снять с паузы") + " — назови !N")
        return {"refused": what}
    name = mr["id"].rsplit("/", 1)[-1]
    if on:
        why = re.sub(r"\S*![0-9]+|https?://\S+/merge_requests/\d+", "", what).strip(" :—–-") or "по просьбе"
        hold.pause(ctx, mr["id"], why, (msg or {}).get("author") or "владелец")
        _send(ctx, msg, f"поставил на паузу {name}: {why} — комменты и пайплайн не трогаю, пока не снимешь")
    else:
        was = hold.resume(ctx, mr["id"])
        if was:
            _send(ctx, msg, f"снял паузу с {name} (была: {was.get('who') or '?'} — {was.get('why') or '?'})")
        else:
            _send(ctx, msg, f"на {name} паузы нет")
    core.mark(ctx, "chat", msg["post_id"])
    return {"hold": mr["id"], "on": on}


def _take_fix(ctx, msg, what: str, tgt: dict) -> dict:
    """«fix»: правка в моём MR этого разговора — очередь work (сборка, push), итог «Сделал: … коммит» в тред."""
    from orchestrator.agents.care.ride import ride_pin
    from orchestrator.agents.inbox import act

    ride = ride_pin.branch_of(what, msg.get("text", ""))
    if ride and not re.search(r"![0-9]+|merge_requests/[0-9]+", what):
        _send(ctx, msg, f"не беру правку в MR: {ride} — накатная ветка, не MR (пин пакета туда — действие pin)")
        return {"refused": what}
    mr = tgt.get("mr") or _fix_mr(ctx, msg, what, tgt)
    if not (mr and mr.get("mine") is True):
        _send(ctx, msg, "не беру правку: не понял, в каком моём MR — назови его (!N или ссылку)")
        return {"refused": what}
    wid = act.queue_work(
        ctx,
        msg["post_id"],
        [{"n": 1, "task": what, "to": act.to_mm(msg)}],
        skey=tgt["skey"],
        ticket=tgt.get("ticket", ""),
        mr=mr,
    )
    if wid:
        _send(ctx, msg, f"взял правку в {mr['id'].rsplit('/', 1)[-1]}: {_short(what)} — коммит пришлю сюда")
    core.mark(ctx, "chat", msg["post_id"])
    return {"post": msg["post_id"], "fix": mr["id"], "queued": wid}


def _take_pin(ctx, msg, what: str) -> dict:
    """«pin»: пакеты в накатную ветку adcu (test/* | temp/*) — только conanfile, граф conan до push (ride_pin).
    Ветка — из действия, сообщения или треда («в ветку из поста»)."""
    from orchestrator.agents.care.ride import ride_pin

    branch = _ride_branch(ctx, msg, what, msg.get("text", ""))
    refs = ride_pin.refs_of(what) or ride_pin.refs_of(msg.get("text", ""))
    if not (branch and refs):
        _send(ctx, msg, "не пиную: нужны накатная ветка (test/… или temp/…) и пакет `имя/версия@atom/канал`")
        return {"refused": what}
    r = ride_pin.pin(ctx, branch, refs, ref=f"{ride_pin.PROJECT}@{branch}")
    if r.get("refused"):
        _send(ctx, msg, f"не закинул в {branch}: {r['refused']}")
    elif r.get("ok"):
        lines = "\n".join(f"- `{d}`" for d in r["done"])
        _send(
            ctx,
            msg,
            f"Закинул в `{branch}` (adcu_soc_sw, только conanfile, граф conan собрался), коммит {r['sha']}:\n{lines}",
        )
    core.mark(ctx, "chat", msg["post_id"])
    return {"post": msg["post_id"], "pin": branch, **{k: v for k, v in r.items() if k != "done"}}


def _take_ride_update(ctx, msg, what: str) -> dict:
    """«ride_update»: влить master в накатную ветку (ride_pin.update); ветка — из действия, сообщения или треда."""
    from orchestrator.agents.care.ride import ride_pin

    branch = _ride_branch(ctx, msg, what, msg.get("text", ""))
    if not branch:
        _send(ctx, msg, "не обновляю: не нашёл накатную ветку (test/… или temp/…)")
        return {"refused": what}
    r = ride_pin.update(ctx, branch, ref=f"{ride_pin.PROJECT}@{branch}")
    _send(ctx, msg, ride_pin.update_text(branch, r))
    core.mark(ctx, "chat", msg["post_id"])
    return {"post": msg["post_id"], "ride_update": branch, **{k: v for k, v in r.items() if k != "kept"}}


WHEN_READY = re.compile(
    r"когда\s+(?:будет\s+|станет\s+)?готов|как\s+(?:только\s+)?(?:будет\s+)?готов|после\s+гейта", re.I
)


def _take_ride_merge(ctx, msg, what: str, tgt: dict) -> dict:
    """«ride_merge»: мой MR adcu — в ветку накатного бота (care/ride_bot). Пост есть и до дедлайна успеваем —
    задание сейчас; иначе — пометка «катать в ближайший накат», джоба ride-bot докинет на следующий пост."""
    from orchestrator.agents.care.ride import ride_bot

    mr = _ride_mr(ctx, what or msg.get("text", ""), tgt)
    if not mr:
        _send(ctx, msg, "не понял, какой мой MR adcu катать — назови ADAS-N или !N")
        return {"refused": what}
    found = re.search(r"[A-Z][A-Z0-9]+-\d+", f"{what} {mr.get('title', '')}")
    key = tgt.get("ticket") or (found.group(0) if found else mr["id"])
    if WHEN_READY.search(f"{what} {msg.get('text', '')}"):  # «…в накат, когда будет готов»
        ride_bot.when_ready(ctx, key, mr, mr.get("title", ""))
        _send(
            ctx, msg, f"{key}: катаю, когда гейт формулы позеленеет — {mr['id'].rsplit('/', 1)[-1]} в ближайший накат"
        )
        core.mark(ctx, "chat", msg["post_id"])
        return {"post": msg["post_id"], "ride_when_ready": key}
    post = ride_bot.latest_post(ctx)
    c = {"key": key, "mr": mr, "desc": mr.get("title", ""), "owner": True}
    bg = units.get(ctx.ledger, key, "bag_gate") or {}
    if not bg.get("ready"):  # накат дорогой: катаю по твоей просьбе, но говорю, что на свежих бегах не проверено
        _send(
            ctx,
            msg,
            f"на свежих бегах {key} не проверен ({bg.get('offline') or 'проверки не было'}) — катаю по твоей просьбе",
        )
    if post and ride_bot.minutes_left(post["ts"], post["deadline"]) >= ride_bot.BUILD_MIN:
        wid = ride_bot.queue_merge(ctx, post, c, reply_to={"channel": msg.get("channel_id"), "root": root_of(msg)})
        _send(
            ctx,
            msg,
            f"взял: {mr['id'].rsplit('/', 1)[-1]} → `{post['branch']}` до {post['deadline'] or 'конца дня'} — "
            "проверю сборку adcu, тесты и что чужие ноды и пины не тронуты; итог — в тред бота",
        )
        core.mark(ctx, "chat", msg["post_id"])
        return {"post": msg["post_id"], "ride_merge": post["branch"], "queued": wid}
    ride_bot.want(ctx, key, mr, mr.get("title", ""), owner=True)
    _send(
        ctx, msg, f"поста наката сейчас нет (или дедлайн прошёл) — {key} докину в ближайший накат, с теми же проверками"
    )
    core.mark(ctx, "chat", msg["post_id"])
    return {"post": msg["post_id"], "ride_want": key}


def _ride_mr(ctx, text: str, tgt: dict) -> dict | None:
    """Мой открытый MR adcu: !N из текста, MR разговора или единственный MR adcu тикета (fail-closed: mine)."""
    from orchestrator.agents.care.ride import ride_pin

    gl = ctx.services.gitlab
    m = re.search(r"!(\d+)|merge_requests/(\d+)", text or "")
    if m:
        mid = f"{ride_pin.PROJECT}!{m.group(1) or m.group(2)}"
        mr = next((x for x in gl.open_mrs() if x["id"] == mid), None)
        return mr if mr and mr.get("mine") is True else None
    if (tgt.get("mr") or {}).get("project") == ride_pin.PROJECT and tgt["mr"].get("mine") is True:
        return tgt["mr"]
    found = re.search(r"[A-Z][A-Z0-9]+-\d+", text or "")
    key = found.group(0) if found else tgt.get("ticket", "")
    mrs = [
        x
        for x in gl.open_mrs()
        if x.get("project") == ride_pin.PROJECT
        and key
        and key in x.get("title", "") + x.get("branch", "")
        and x.get("mine") is True
    ]
    return mrs[0] if len(mrs) == 1 else None


def queue_task(ctx, msg, key: str, request: str):
    """Задание task.run по тикету с готовым запросом (упоминание: «<автор> в треде просит: …»); итог — в тред."""
    return queue.enqueue(
        ctx,
        TASK_KIND,
        f"{key}#{msg['post_id']}",
        {**{k: msg.get(k) for k in ("post_id", "channel_id", "root_id", "text")}, "ticket": key, "request": request},
    )


_WRITE = re.compile(
    r"(?i)\b(почини|исправь|поправь|закоммить|запушь|перезапусти|рестарт|опубликуй|напиши в (тикет|jira|mr)|"
    r"(добавь|оставь) комментари|внеси правк|правк[ау] в\b|в импорт)"
)


def _take_work(ctx, msg, task: str) -> dict:
    """Долгая работа: в очередь work (задача — от модели или текст сообщения при явном «в фоне») + «взял»
    в тред — без модели. Фоновый ход только читает: задача с записью — не в очередь (22.11 ревью сессий: «почини
    и перезапусти» ушло в фон, ход упёрся в права и вернул «не смог»)."""
    if _WRITE.search(task or ""):
        _send(
            ctx,
            msg,
            f"в фон не беру: «{_short(task)}» — это запись, а фоновый ход только читает. Правка кода в репе задачи — "
            "скажи «сделай ADAS-N» (задача) или попроси правку в MR; правку и перезапуск оркестратора, публикацию в "
            "Jira делаешь ты — могу подготовить diff или текст.",
        )
        core.mark(ctx, "chat", msg["post_id"])
        return {"post": msg["post_id"], "queued": None, "refused": "write"}
    wid = queue.enqueue(ctx, WORK_KIND, msg["post_id"], {**msg, "bg_task": task})
    if wid:
        _send(ctx, msg, f"взял: {_short(task)} — делаю в фоне, итог напишу сюда")
    core.mark(ctx, "chat", msg["post_id"])  # в очереди — сообщение обработано: poll его больше не берёт
    ctx.ledger.audit("chat.queued", msg["post_id"], "ok" if not ctx.dry_run else "dry", task[:60], run_id=ctx.run_id)
    return {"post": msg["post_id"], "queued": wid}


_KEY = re.compile(r"\b([A-Z][A-Z0-9]+-\d+)\b")


def _take_task(ctx, msg, todo: str, change: bool = False, said: str = "") -> dict:
    """Действие do <ключ>: проверка (тикет есть и назначен на меня) → в очередь work задание task.run → «взял».
    Без модели. Чужой / несуществующий тикет — ответ в тред, без очереди. said — текст ответа хода модели: назвал эту
    задачу («Взял в работу ADAS-N…») — своё «взял» не шлём (27.11 тред ADAS-55590 — два ответа подряд); отказ и «уже в
    работе» — всегда."""
    m = _KEY.search(todo.upper())
    key = m.group(1) if m else ""
    jira = ctx.services.jira
    rows = jira.search(f"key = {key} AND assignee = currentUser()", limit=1) if key and jira else []
    if not rows:
        if key:
            _send(ctx, msg, f"не беру: {key} не найдена или назначена не на тебя")
        else:
            _send(ctx, msg, f"не беру: не понял, какую задачу ({_short(todo, 80)})")
        core.mark(ctx, "chat", msg["post_id"])
        return {"post": msg["post_id"], "refused": key or todo}
    from orchestrator.agents.inbox import act

    busy = act.task_busy(ctx, key)
    payload = {**msg, "ticket": key, **({"change": True} if change else {})}
    wid = None if busy else queue.enqueue(ctx, TASK_KIND, f"{key}#{msg['post_id']}", payload)
    if busy:
        _send(ctx, msg, f"{key} уже в работе — итог напишу в её тред")
    elif wid and not re.search(rf"(?<![\w-]){re.escape(key)}(?!\d)", said or ""):
        summary = rows[0].get("summary", "")
        _send(ctx, msg, f"взял: {key} — {summary}. Делаю: анализ, правки, MR по репам; ссылки пришлю сюда")
    core.mark(ctx, "chat", msg["post_id"])
    ctx.ledger.audit("chat.task", msg["post_id"], "ok" if not ctx.dry_run else "dry", key, run_id=ctx.run_id)
    return {"post": msg["post_id"], "task": key, "queued": wid}


def _mr_link(ref: str) -> str:
    proj, _, iid = ref.partition("!")
    return f"[{ref.rsplit('/', 1)[-1]}]({identity.gitlab_url()}/{proj}/-/merge_requests/{iid})" if iid else ref


_ASK_TICKET = re.compile(r"завед|завест|заводи|оформ|тикет|задач[уиа]\b|в\s+jira|в\s+жир", re.I)


def _ticket_asked(ctx, c) -> str:
    """Тикет — только по явной просьбе в сообщении. 20.11: «разбери и предложи решение» дважды кончилось задачами
    ADAS-55318/55322 на меня — модель сама дописала ticket в блок действий вопреки промпту.
    03.12: «сделай правки в аддоне, создай мр» — тикет отклонён (слов «задача» нет), do: new остался без тикета, правка
    не пошла. Тикет, который тем же блоком берут в работу, — носитель правок, о которых просили: пропускаем."""
    if getattr(c, "takes_new", False) or _ASK_TICKET.search(c.query or ""):
        return ""
    return "задачу не завожу — в сообщении не просили; нужна — напиши «заведи задачу»"


# --- команды, которые раньше ловил регэксп до модели (03.12): решение — модель (блок actions), исполнение — код ---------
# «закрой задачу» без ключа, «мои MR статус» мимо шаблона ^…$ уходили модели, у которой этих действий не было.
_MR_TEXT = re.compile(r"\S*![0-9]+|https?://\S+/merge_requests/\d+")


def _ticket_of(c) -> str:
    """Ключ задачи: из аргумента действия, иначе — задача разговора (тред задачи / MR задачи)."""
    m = _KEY.search((c.arg or "").upper())
    return m.group(1) if m else (c.tgt or {}).get("ticket", "")


def _need_ticket(ctx, c) -> str:
    return "" if _ticket_of(c) else "не понял, какую задачу — назови ключ (ADAS-N)"


def _done_text(ctx, c, kind: str, text: str) -> dict:
    """Итог исполнителя — строкой в тред (факт от кода рядом со словами модели)."""
    _send(ctx, c.msg, text)
    core.mark(ctx, "chat", c.msg["post_id"])
    return {kind: text[:200]}


def _take_close(ctx, c) -> dict:
    """«close»: закрыть задачу, если все MR по ключу смержены (свежий поиск); открыт — отказ с MR."""
    from orchestrator.agents.care.tickets.close import close_by_command

    return _done_text(ctx, c, "close", close_by_command(ctx, _ticket_of(c)))


def _take_to_review(ctx, c) -> dict:
    """«to_review»: задача в In Review (jira_close.review_status) с коротким комментарием."""
    from orchestrator.agents.care.tickets.analysis_review import review_by_command

    return _done_text(ctx, c, "to_review", review_by_command(ctx, _ticket_of(c)))


def _lessons_arg(arg: str) -> tuple[str, int | None]:
    """«ADAS-N accept» | «ADAS-N reject [номер]» → (accept|reject, номер)."""
    low = (arg or "").lower()
    if re.search(r"\breject\b|отклон", low):
        n = re.search(r"(?:reject|отклон\w*)\D*?(\d{1,2})\s*$", low)
        return "reject", int(n.group(1)) if n else None
    return "accept", None


def _take_lessons(ctx, c) -> dict:
    """«lessons»: принять предложенные уроки задачи (дописать в SKILL.md, коммит) или отклонить все / один."""
    from orchestrator.agents.care.tickets import lessons

    how, n = _lessons_arg(c.arg)
    key = _ticket_of(c)
    text = lessons.reject(ctx, key, n) if how == "reject" else lessons.accept(ctx, key)
    return _done_text(ctx, c, "lessons", text)


def _describe_mr(c) -> str:
    m = _MR_TEXT.search(c.arg or "")
    return m.group(0) if m else ((c.tgt or {}).get("mr") or {}).get("id", "")


def _take_describe(ctx, c) -> dict:
    """«describe»: черновик описания MR по диффу и тикету — ход модели в очереди work, итог — в тред."""
    from orchestrator.agents.inbox.mm_work import DESCRIBE_KIND

    wid = queue.enqueue(ctx, DESCRIBE_KIND, c.msg["post_id"], {**c.msg, "mr": _describe_mr(c)})
    return _done_text(
        ctx, c, "describe", "пишу описание по диффу и тикету — отвечу сюда" if wid else "описание уже пишется"
    )


def _take_digest(ctx, c) -> dict:
    """«digest»: тот же дайджест, что утром, ответом в тред (ходы по сессиям задач — долго: в очередь work)."""
    from orchestrator.agents.inbox.mm_work import DIGEST_KIND

    wid = queue.enqueue(ctx, DIGEST_KIND, c.msg["post_id"], dict(c.msg))
    return _done_text(
        ctx, c, "digest", "собираю дайджест — пришлю сюда через пару минут" if wid else "дайджест уже собирается"
    )


def _take_attach(ctx, c) -> dict:
    """«attach»: файл orcbags (график PNG, CSV PlotJuggler, .rrd Rerun) — вложением в ответ этого хода."""
    from orchestrator.agents.inbox import status

    try:
        return {"attach": status.attach(ctx, c.msg, c.arg)}
    except (ValueError, OSError) as e:  # не тот путь — строкой в тред, ход не повторяем
        _send(ctx, c.msg, f"не прикладываю: {e}")
        return {"refused": str(e)[:200]}


# --- возможности чата (agents/capabilities): порядок регистрации = порядок строк в промпте chat.mm -------------------------
def _register() -> None:
    """Возможности чата. Строки промпта — config/prompts/actions.md (секция = имя возможности, step_<имя> — для
    шагов «до закрытия»); здесь — только рамка, проверка и исполнители."""
    from orchestrator.agents import capabilities as caps
    from orchestrator.agents.care.ride import ride_pin

    S, mm = caps.Capability, "mm"
    caps.register(
        S(
            "ticket",
            "new_ticket",
            {mm: lambda ctx, c: _make_ticket(ctx, c.msg, f"{c.query}\n\n(что оформить: {c.arg})")},
            check=_ticket_asked,
        )
    )
    caps.register(S("do", "task_my_ticket", {mm: _do}))
    caps.register(
        S(
            "fix",
            "fix_my_mr",
            {
                mm: lambda ctx, c: _take_fix(ctx, c.msg, c.arg, c.tgt),
                "gl": lambda ctx, c: _gitlab().fix_in_thread(ctx, c),
            },
            check=lambda ctx, c: _gitlab().check_fix(ctx, c),
        )
    )
    caps.register(
        S(
            "restore",
            "restore_file",
            {"gl": lambda ctx, c: _restore().restore_in_thread(ctx, c)},
            check=lambda ctx, c: _restore().check(ctx, c),
        )
    )
    caps.register(
        S(
            "pin",
            "ride_pin",
            {mm: lambda ctx, c: _take_pin(ctx, c.msg, c.arg)},
            check=ride_pin.check_pin,
        )
    )
    caps.register(
        S(
            "ride_update",
            "ride_update",
            {mm: lambda ctx, c: _take_ride_update(ctx, c.msg, c.arg)},
            check=ride_pin.check_update,
        )
    )
    caps.register(S("aw_task", "new_ticket", {mm: lambda ctx, c: _aw().take_task(ctx, c.msg, c.arg, _send)}))
    caps.register(
        S(
            "aw_migrate",
            "task_my_ticket",
            {mm: lambda ctx, c: _aw().take_migrate(ctx, c.msg, c.arg, c.tgt, _send, queue_task, c.new)},
        )
    )
    caps.register(S("ride_check", "read", {mm: lambda ctx, c: _aw().take_ride_check(ctx, c.msg, c.arg, c.tgt, _send)}))
    caps.register(S("ride_merge", "ride_merge", {mm: lambda ctx, c: _take_ride_merge(ctx, c.msg, c.arg, c.tgt)}))
    caps.register(S("wait", "answer", {mm: lambda ctx, c: _take_wait(ctx, c.msg, c.arg, c.tgt, True, c.new)}))
    caps.register(S("unwait", "answer", {mm: lambda ctx, c: _take_wait(ctx, c.msg, c.arg, c.tgt, False, c.new)}))
    caps.register(S("pause", "mr_hold", {mm: lambda ctx, c: _take_hold(ctx, c.msg, c.arg, c.tgt, True)}))
    caps.register(S("resume", "mr_hold", {mm: lambda ctx, c: _take_hold(ctx, c.msg, c.arg, c.tgt, False)}))
    caps.register(S("close", "close_ticket", {mm: _take_close}, check=_need_ticket))
    caps.register(S("to_review", "ticket_status", {mm: _take_to_review}, check=_need_ticket))
    caps.register(S("lessons", "lessons", {mm: _take_lessons}, check=_need_ticket))
    caps.register(
        S(
            "describe",
            "read",
            {mm: _take_describe},
            check=lambda ctx, c: "" if _describe_mr(c) else "не понял, какой MR описать — назови !N",
        )
    )
    caps.register(S("digest", "read", {mm: _take_digest}))
    caps.register(S("background", "read", {mm: lambda ctx, c: _take_work(ctx, c.msg, c.arg)}))
    caps.register(S("attach", "read", {mm: _take_attach}))
    caps.register(S("answer", "answer"))  # ответ фактами (политика act: answer) — не действие блока


def _restore():
    from orchestrator.agents.inbox import restore

    return restore


def _aw():
    from orchestrator.agents.inbox import aw

    return aw


def _gitlab():
    from orchestrator.agents.inbox import gitlab

    return gitlab


_register()
