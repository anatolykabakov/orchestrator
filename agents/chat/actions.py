"""Блок действий в ответе модели чата и их исполнители: тикет, задача, правка, пауза, ожидания, накат, фон.

Чат (MM — agents/chat/mm, GitLab — inbox/gitlab_chat) делает ход модели; она в конце ответа даёт блок
```json {"actions": [...]}```. Здесь он разбирается (actions) и исполняется (run_actions) через реестр возможностей
(agents/capabilities): проверка и рамки — кодом, ответ — по адресу просьбы (agents/shared/status), какой бы ни был вход."""

from __future__ import annotations

import json
import os
import re

from orchestrator.core.services import identity, units
from orchestrator.agents.shared import prompts
from orchestrator.agents.shared.session import READER

from orchestrator.agents.shared import inbox, status
from orchestrator.agents.work import queue
from orchestrator.agents.shared.act import TASK_KIND
from orchestrator.agents.chat.mm_base import WORK_KIND, short, root_of, thread_key
from orchestrator.agents.chat.mm_context import ride_branch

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


def actions(text: str, where: str = "mm") -> tuple[str, list[dict], bool]:
    """Ответ модели → (текст человеку, действия по порядку, блок битый).
    Действия — последний блок ```json {"actions": [{"ticket": …}, {"do": "KEY"|"new"}, {"background": …}]}```
    в конце ответа: текст остаётся текстом (длинный markdown в JSON-строке qwen ломает), JSON — только короткие
    действия. Несколько в одном ходе — составные просьбы («заведи и сделай»)."""
    from orchestrator.agents.shared import capabilities as caps

    keys = caps.names(where)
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


def run_actions(
    ctx,
    to: dict,
    where: str,
    query: str,
    text: str,
    acts: list[dict],
    tgt: dict | None = None,
    said: str | None = None,
    thread: str = "",
) -> dict:
    """Действия блока по порядку через реестр возможностей (проверки — кодом, рамки автономии), потом ответ хода в
    тред одним сообщением. «do: new» — ключ тикета, заведённого этим же блоком. Сбой до первого сделанного —
    исключение (повтор хода); после — ошибка строкой в ответ, сделанное не повторяется."""
    from orchestrator.agents.shared import capabilities as caps

    out = {"actions": []}
    new = ""
    takes_new = any(str(a.get("do", "")).lower() == "new" for a in acts)
    for a in acts:
        k, v = next(iter(a.items()))
        call = caps.Call(
            arg=v,
            to=to,
            text=(to.get("mm") or {}).get("text") or query,
            query=query,
            thread=thread,
            tgt=tgt or {},
            new=new,
            out=out,
            change=bool(a.get("change")),
            said=text if said is None else said,
            takes_new=takes_new,
        )
        mode, why = caps.can(ctx, k, call, where)
        if mode != "auto" and mode != "notify":  # рамки автономии (ask / off) или проверка не прошла (no)
            status.say(ctx, to, f"не делаю «{k}»: {why}")
            out["actions"].append({k: {"refused": "autonomy" if mode in ("ask", "off") else why}})
            continue
        try:
            r = caps.run(ctx, k, call)
            status.done(ctx, to)  # сделано — повтор хода (сбой дальше) его не повторит
            new = r.get("ticket") or new
        except Exception as e:
            if not out["actions"]:
                raise
            ctx.log.warn(f"chat {status.request_key(to)}: действие {k} не прошло — {type(e).__name__}: {e}"[:300])
            status.say(ctx, to, f"не получилось ({k}: {short(v, 60)}): {type(e).__name__}: {short(str(e), 160)}")
            r = {"error": str(e)[:200]}
        out["actions"].append({k: r})
        out.update(r)  # прежняя форма итога: ticket / queued / task
    out["chars"] = status.finish(ctx, to, text)
    status.done(ctx, to)
    return out


def _do(ctx, c) -> dict:
    """«do»: задача Jira в работу; «new» — тикет, заведённый этим же блоком."""
    key = c.new if c.arg.lower() == "new" else c.arg
    if key:
        return _take_task(ctx, c, key)
    if ctx.dry_run and "draft" in c.out:  # dry: тикет — черновик, ключа нет; живьём взяли бы его
        ctx.log.info(f"[dry] would take new ticket «{c.out['draft'][:60]}» в работу")
        return {"dry_take": "new"}
    status.say(ctx, c.to, "не беру: тикет этим ходом не заведён — не знаю, какую задачу")
    return {"refused": c.arg}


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


def _make_ticket(ctx, c) -> dict:
    """Команда @qwen «заведи тикет»: тред MM → тикет на меня (make_ticket)."""
    return make_ticket(ctx, c.to, c.query, c.arg)


def make_ticket(ctx, to: dict, query: str, what: str, done_line: str = "") -> dict:
    """Тред MM → тикет на меня (пересказ треда ходом в его сессии); в тред ссылка. Общее у команды @qwen и просьбы
    коллеги (agents/chat/mention, вердикт ticket). done_line — строка в тред вместо «Завёл задачу …» (её дописывает
    вызывающий, если сразу берёт задачу в работу). → {"ticket": ключ} | {"draft": заголовок} (dry)."""
    msg = to["mm"]
    root = os.path.expanduser(ctx.settings.get("chat.root", "~") or "~")
    tracedir = os.path.join(os.path.dirname(ctx.ledger.path), "traces")
    skey = thread_key(msg)
    resume = ctx.ledger.get_state(skey, "") or ""
    data, sid = ctx.services.engine.run_json(
        prompts.render("inbox.ticket_from_thread", query=f"{query}\n\n(что оформить: {what})"),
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
        return {"draft": summary}
    from orchestrator.agents.shared import new_ticket

    key, ok = new_ticket.for_me(ctx, summary, description)
    status.done(ctx, to)  # тикет заведён — повтор не должен завести второй
    ctx.ledger.audit("inbox.ticket", key, "ok", f"{msg['post_id']} {summary[:60]}", run_id=ctx.run_id)
    assigned = "на тебя" if ok else ""
    # сессию треда задаче НЕ отдаём: задача стартует со своей сессии, контекст треда — в описании тикета (пересказ
    # уже сделан этим ходом). Аудит сессий 21.11: план ADAS-54796 стартовал со 172 тыс. токенов истории треда
    url = f"{identity.jira_url().rstrip('/')}/browse/{key}"
    line = f"Завёл задачу [{key}]({url}) {assigned or '(назначь на себя — не назначилась)'}: {summary}"
    status.say(ctx, to, (line + done_line) if assigned else line)
    return {"ticket": key, "assigned": bool(assigned)}


def _take_wait(ctx, c, add: bool) -> dict:
    """«ждём …» — пререквизит задачи разговора (agents/open_items: тип по тексту — MR, релиз, пакет, заезд, ответ);
    «дождались …» — закрыть подходящий (или единственный открытый) и, если больше нечего ждать, продолжить задачу."""
    from orchestrator.agents import open_items as OI

    what, tgt = c.arg, c.tgt
    unit = c.new or tgt.get("ticket") or (units.unit(tgt["mr"]) if tgt.get("mr") else "")
    if not unit:
        status.say(ctx, c.to, "не понял, к какой задаче — назови её (ADAS-N) или MR")
        return {"refused": what}
    if add:
        rows = OI.from_needs(ctx, unit, what, source="chat")
        if rows:
            status.say(ctx, c.to, f"записал в {unit}: ждём — " + "; ".join(r["what"] for r in rows))
        else:
            status.say(ctx, c.to, f"в {unit} это уже ждём")
        return {"unit": unit, "added": len(rows)}
    opened = OI.open_list(ctx.ledger, unit, OI.OTHERS)
    words = {w for w in what.lower().split() if len(w) > 3}
    hit = [p for p in opened if p["ref"].lower() in what.lower() or words & set(p["what"].lower().split())]
    hit = hit or (opened if len(opened) == 1 else [])
    if not hit:
        waiting = "; ".join(p["what"] for p in opened) or "ничего"
        status.say(ctx, c.to, f"в {unit} не нашёл, что закрыть: ждём — {waiting}")
        return {"unit": unit, "closed": 0}
    for p in hit:
        OI.close(ctx, unit, p["id"], f"по твоей отметке: {what[:80]}")
    resumed = OI.maybe_resume(ctx, unit, [p["what"] for p in hit])
    text = f"отметил в {unit}: дождались — " + "; ".join(p["what"] for p in hit)
    if resumed:
        text += " — продолжение задачи в очереди"
    status.say(ctx, c.to, text)
    return {"unit": unit, "closed": len(hit), "resumed": resumed}


def _fix_mr(ctx, message: str, what: str, tgt: dict) -> dict | None:
    """Разговор о задаче, а правка — в MR: MR из текста правки / сообщения («в !182») среди моих MR, иначе
    единственный открытый MR задачи (11:44: «доделай ADAS-52713» → правка в !182 отклонена «не понял, в каком MR»)."""
    from orchestrator.agents.chat import sessions

    try:
        _, index = sessions.catalog(ctx)
    except Exception:  # noqa: BLE001
        return None
    key = ""
    for text in (what, message):  # сначала текст правки (там MR), потом сообщение (там часто тикет)
        key = sessions.match(index, text)
        if key.startswith("mr:"):
            return index[key]["mr"]
    ticket = tgt.get("ticket") or (index.get(key) or {}).get("ticket", "")
    mrs = [v["mr"] for k, v in index.items() if k.startswith("mr:") and ticket and v.get("ticket") == ticket]
    return mrs[0] if len(mrs) == 1 else None


def _take_hold(ctx, c, on: bool) -> dict:
    """«pause» / «resume»: пауза на мой MR — gitlab-comments и fix-pipeline его не трогают, пока не сниму.
    MR — из текста (!N, ссылка) среди моих, иначе MR разговора / единственный MR задачи."""
    from orchestrator.agents.shared import hold

    what = c.arg
    mr = _fix_mr(ctx, c.text, what, {}) if _MR_TEXT.search(what) else None
    mr = mr or c.tgt.get("mr") or _fix_mr(ctx, c.text, what, c.tgt)
    if not (mr and mr.get("mine") is True):
        status.say(ctx, c.to, "не понял, какой мой MR " + ("поставить на паузу" if on else "снять с паузы") + " — назови !N")
        return {"refused": what}
    name = mr["id"].rsplit("/", 1)[-1]
    if on:
        why = _MR_TEXT.sub("", what).strip(" :—–-") or "по просьбе"
        hold.pause(ctx, mr["id"], why, status.who(c.to))
        status.say(ctx, c.to, f"поставил на паузу {name}: {why} — комменты и пайплайн не трогаю, пока не снимешь")
    else:
        was = hold.resume(ctx, mr["id"])
        if was:
            status.say(ctx, c.to, f"снял паузу с {name} (была: {was.get('who') or '?'} — {was.get('why') or '?'})")
        else:
            status.say(ctx, c.to, f"на {name} паузы нет")
    return {"hold": mr["id"], "on": on}


def _take_fix(ctx, c) -> dict:
    """«fix»: правка в моём MR разговора — очередь work (сборка, push), итог «Сделал: … коммит» ответом сюда."""
    from orchestrator.agents.ride import ride_pin
    from orchestrator.agents.shared import act
    from orchestrator.agents.shared.session import session_key

    what = c.arg
    ride = ride_pin.branch_of(what, c.text)
    if ride and not _MR_TEXT.search(what):
        status.say(ctx, c.to, f"не беру правку в MR: {ride} — накатная ветка, не MR (пин пакета туда — действие pin)")
        return {"refused": what}
    mr = c.tgt.get("mr") or _fix_mr(ctx, c.text, what, c.tgt)
    if not (mr and mr.get("mine") is True):
        status.say(ctx, c.to, "не беру правку: не понял, в каком моём MR — назови его (!N или ссылку)")
        return {"refused": what}
    wid = act.queue_work(
        ctx,
        status.request_key(c.to),
        [{"n": 1, "task": what, "to": c.to}],
        skey=c.tgt.get("skey") or session_key(mr),
        ticket=c.tgt.get("ticket", ""),
        mr=mr,
    )
    if wid:
        status.say(ctx, c.to, f"взял правку в {mr['id'].rsplit('/', 1)[-1]}: {short(what)} — коммит пришлю сюда")
    return {"fix": mr["id"], "queued": wid}


def _take_pin(ctx, c) -> dict:
    """«pin»: пакеты в накатную ветку adcu (test/* | temp/*) — только conanfile, граф conan до push (ride_pin).
    Ветка — из действия, сообщения или треда MM («в ветку из поста»)."""
    from orchestrator.agents.ride import ride_pin

    what = c.arg
    branch = ride_branch(ctx, c.to["mm"], what, c.text)
    refs = ride_pin.refs_of(what) or ride_pin.refs_of(c.text)
    if not (branch and refs):
        status.say(ctx, c.to, "не пиную: нужны накатная ветка (test/… или temp/…) и пакет `имя/версия@atom/канал`")
        return {"refused": what}
    r = ride_pin.pin(ctx, branch, refs, ref=f"{ride_pin.PROJECT}@{branch}")
    if r.get("refused"):
        status.say(ctx, c.to, f"не закинул в {branch}: {r['refused']}")
    elif r.get("ok"):
        lines = "\n".join(f"- `{d}`" for d in r["done"])
        status.say(
            ctx,
            c.to,
            f"Закинул в `{branch}` (adcu_soc_sw, только conanfile, граф conan собрался), коммит {r['sha']}:\n{lines}",
        )
    return {"pin": branch, **{k: v for k, v in r.items() if k != "done"}}


def _take_ride_update(ctx, c) -> dict:
    """«ride_update»: влить master в накатную ветку (ride_pin.update); ветка — из действия, сообщения или треда."""
    from orchestrator.agents.ride import ride_pin

    branch = ride_branch(ctx, c.to["mm"], c.arg, c.text)
    if not branch:
        status.say(ctx, c.to, "не обновляю: не нашёл накатную ветку (test/… или temp/…)")
        return {"refused": c.arg}
    r = ride_pin.update(ctx, branch, ref=f"{ride_pin.PROJECT}@{branch}")
    status.say(ctx, c.to, ride_pin.update_text(branch, r))
    return {"ride_update": branch, **{k: v for k, v in r.items() if k != "kept"}}


WHEN_READY = re.compile(
    r"когда\s+(?:будет\s+|станет\s+)?готов|как\s+(?:только\s+)?(?:будет\s+)?готов|после\s+гейта", re.I
)


def _take_ride_merge(ctx, c) -> dict:
    """«ride_merge»: мой MR adcu — в ветку накатного бота (agents/ride/ride_bot). Пост есть и до дедлайна успеваем —
    задание сейчас; иначе — то же задание ждёт ближайший пост (и зелёный гейт формулы, если «когда будет готов»)."""
    from orchestrator.agents.ride import ride_bot

    what, tgt, msg = c.arg, c.tgt, c.to["mm"]
    mr = _ride_mr(ctx, what or c.text, tgt)
    if not mr:
        status.say(ctx, c.to, "не понял, какой мой MR adcu катать — назови ADAS-N или !N")
        return {"refused": what}
    found = re.search(r"[A-Z][A-Z0-9]+-\d+", f"{what} {mr.get('title', '')}")
    key = tgt.get("ticket") or (found.group(0) if found else mr["id"])
    name = mr["id"].rsplit("/", 1)[-1]
    # «…в накат, когда будет готов» — только если так написал я: 08.12 ADAS-52487 модель сама дописала «когда будет
    # готов» в аргумент («MR не влиты, пины @atom/mr-N») — накат и есть катка несмерженного, проверки — ride_work
    card = {"key": key, "mr": mr, "desc": mr.get("title", ""), "owner": True}
    reply_to = {"channel": msg.get("channel_id"), "root": root_of(msg)}
    if WHEN_READY.search(c.text or ""):
        wid = ride_bot.queue_next(ctx, card, reply_to, when_ready=True)
        status.say(ctx, c.to, f"{key}: катаю, когда гейт формулы позеленеет — {name} в ближайший накат")
        return {"ride_when_ready": key, "queued": wid}
    post = ride_bot.latest_post(ctx)
    bg = units.get(ctx.ledger, key, "bag_gate") or {}
    if not bg.get("ready"):  # накат дорогой: катаю по твоей просьбе, но говорю, что на свежих бегах не проверено
        checked = bg.get("offline") or "проверки не было"
        status.say(ctx, c.to, f"на свежих бегах {key} не проверен ({checked}) — катаю по твоей просьбе")
    if post and ride_bot.minutes_left(post["ts"], post["deadline"]) >= ride_bot.BUILD_MIN:
        wid = ride_bot.queue_merge(ctx, post, card, reply_to=reply_to)
        status.say(
            ctx,
            c.to,
            f"взял: {name} → `{post['branch']}` до {post['deadline'] or 'конца дня'} — "
            "проверю сборку adcu, тесты и что чужие ноды и пины не тронуты; итог — в тред бота",
        )
        return {"ride_merge": post["branch"], "queued": wid}
    wid = ride_bot.queue_next(ctx, card, reply_to)
    status.say(ctx, c.to, f"поста наката сейчас нет (или дедлайн прошёл) — {key} докину в ближайший накат, с теми же проверками")
    return {"ride_want": key, "queued": wid}


def _ride_mr(ctx, text: str, tgt: dict) -> dict | None:
    """Мой открытый MR adcu: !N из текста, MR разговора или единственный MR adcu тикета (fail-closed: mine)."""
    from orchestrator.agents.ride import ride_pin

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


def queue_task(ctx, to: dict, key: str, request: str = "", thread: str = "", change: bool = False):
    """Задание task.run по тикету; итог — по адресу просьбы. request / thread пустые — из треда MM (mm_work)."""
    payload = {"to": to, "ticket": key, "request": request, "thread": thread, **({"change": True} if change else {})}
    return queue.enqueue(ctx, TASK_KIND, f"{key}#{status.request_key(to)}", payload)


_WRITE = re.compile(
    r"(?i)\b(почини|исправь|поправь|закоммить|запушь|перезапусти|рестарт|опубликуй|напиши в (тикет|jira|mr)|"
    r"(добавь|оставь) комментари|внеси правк|правк[ау] в\b|в импорт)"
)


def _take_work(ctx, c) -> dict:
    """Долгая работа: в очередь work (задача — от модели или текст сообщения при явном «в фоне») + «взял»
    в тред — без модели. Фоновый ход только читает: задача с записью — не в очередь (22.11 ревью сессий: «почини
    и перезапусти» ушло в фон, ход упёрся в права и вернул «не смог»)."""
    task = c.arg
    if _WRITE.search(task or ""):
        status.say(
            ctx,
            c.to,
            f"в фон не беру: «{short(task)}» — это запись, а фоновый ход только читает. Правка кода в репе задачи — "
            "скажи «сделай ADAS-N» (задача) или попроси правку в MR; правку и перезапуск оркестратора, публикацию в "
            "Jira делаешь ты — могу подготовить diff или текст.",
        )
        return {"queued": None, "refused": "write"}
    k = status.request_key(c.to)
    wid = queue.enqueue(ctx, WORK_KIND, k, {"to": c.to, "bg_task": task})
    if wid:
        status.say(ctx, c.to, f"взял: {short(task)} — делаю в фоне, итог напишу сюда")
    ctx.ledger.audit("chat.queued", k, "ok" if not ctx.dry_run else "dry", task[:60], run_id=ctx.run_id)
    return {"queued": wid}


_KEY = re.compile(r"\b([A-Z][A-Z0-9]+-\d+)\b")


def _take_task(ctx, c, todo: str) -> dict:
    """Действие do <ключ>: проверка (тикет есть и назначен на меня) → в очередь work задание task.run → «взял».
    Без модели. Чужой / несуществующий тикет — ответ в тред, без очереди. Ответ хода уже назвал эту задачу
    («Взял в работу ADAS-N…», c.said) — своё «взял» не шлём (27.11 тред ADAS-55590 — два ответа подряд)."""
    from orchestrator.agents.shared import act

    m = _KEY.search(todo.upper())
    key = m.group(1) if m else ""
    jira = ctx.services.jira
    rows = jira.search(f"key = {key} AND assignee = currentUser()", limit=1) if key and jira else []
    if not rows:
        if key:
            status.say(ctx, c.to, f"не беру: {key} не найдена или назначена не на тебя")
        else:
            status.say(ctx, c.to, f"не беру: не понял, какую задачу ({short(todo, 80)})")
        return {"refused": key or todo}
    busy = act.task_busy(ctx, key)
    # из MM просьбу и тред задача дочитает сама (уточнения после просьбы); из GitLab — передаём здесь
    request = "" if "mm" in c.to else c.query
    wid = None if busy else queue_task(ctx, c.to, key, request, c.thread, c.change)
    if busy:
        status.say(ctx, c.to, f"{key} уже в работе — итог напишу в её тред")
    elif wid and not re.search(rf"(?<![\w-]){re.escape(key)}(?!\d)", c.said or ""):
        summary = rows[0].get("summary", "")
        status.say(ctx, c.to, f"взял: {key} — {summary}. Делаю: анализ, правки, MR по репам; ссылки пришлю сюда")
    ctx.ledger.audit("chat.task", status.request_key(c.to), "ok" if not ctx.dry_run else "dry", key, run_id=ctx.run_id)
    return {"task": key, "queued": wid}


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


# просьба и сделать: повелительные глаголы работы. Не «добавь/исправь» — так пишут саму задачу («заведи задачу … Добавь
# тест»), и не «сделать» — инфинитив бывает в описании («заведи задачу: сделать X»)
_ASK_DO = re.compile(r"\b(сделай|делай|реализуй|выполни|займись|возьми|запили|приступ\w*|доведи|начни)\b", re.I)


def _do_asked(ctx, c) -> str:
    """do: new — только если просят и сделать. 10.12 appware!400: «заведи задачу AccessibleMqttNode … Добавь тест …» —
    модель дописала do: new, оркестратор завёл ADAS-56223 и сам сделал MR, а просили только задачу. Просьба без слов
    «задача» («сделай правки, создай мр», 03.12) — тикет здесь носитель правок, её не трогаем."""
    if str(c.arg or "").lower() != "new" or not getattr(c, "new", ""):  # тикета этим блоком нет — откажет сам _do
        return ""
    if not _ASK_TICKET.search(c.query or "") or _ASK_DO.search(c.query or ""):
        return ""
    return "только завёл задачу — делать не просили; нужно — напиши «сделай»"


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
    """Итог исполнителя — строкой в ответ (факт от кода рядом со словами модели)."""
    status.say(ctx, c.to, text)
    return {kind: text[:200]}


def _take_close(ctx, c) -> dict:
    """«close»: закрыть задачу, если все MR по ключу смержены (свежий поиск); открыт — отказ с MR."""
    from orchestrator.agents.tickets.close import close_by_command

    return _done_text(ctx, c, "close", close_by_command(ctx, _ticket_of(c)))


def _take_to_review(ctx, c) -> dict:
    """«to_review»: задача в In Review (jira_close.review_status) с коротким комментарием."""
    from orchestrator.agents.task.analysis_review import review_by_command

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
    from orchestrator.agents.task import lessons

    how, n = _lessons_arg(c.arg)
    key = _ticket_of(c)
    text = lessons.reject(ctx, key, n) if how == "reject" else lessons.accept(ctx, key)
    return _done_text(ctx, c, "lessons", text)


def _describe_mr(c) -> str:
    m = _MR_TEXT.search(c.arg or "")
    return m.group(0) if m else ((c.tgt or {}).get("mr") or {}).get("id", "")


def _take_describe(ctx, c) -> dict:
    """«describe»: черновик описания MR по диффу и тикету — ход модели в очереди work, итог — ответом сюда."""
    from orchestrator.agents.chat.mm_work import DESCRIBE_KIND

    wid = queue.enqueue(ctx, DESCRIBE_KIND, status.request_key(c.to), {"to": c.to, "mr": _describe_mr(c)})
    return _done_text(
        ctx, c, "describe", "пишу описание по диффу и тикету — отвечу сюда" if wid else "описание уже пишется"
    )


def _take_digest(ctx, c) -> dict:
    """«digest»: тот же дайджест, что утром, ответом сюда (ходы по сессиям задач — долго: в очередь work)."""
    from orchestrator.agents.chat.mm_work import DIGEST_KIND

    wid = queue.enqueue(ctx, DIGEST_KIND, status.request_key(c.to), {"to": c.to})
    return _done_text(
        ctx, c, "digest", "собираю дайджест — пришлю сюда через пару минут" if wid else "дайджест уже собирается"
    )


def _take_attach(ctx, c) -> dict:
    """«attach»: файл orcbags (график PNG, CSV PlotJuggler, .rrd Rerun) — вложением в ответ этого хода."""
    try:
        return {"attach": status.attach(ctx, c.to, c.arg)}
    except (ValueError, OSError) as e:  # не тот путь — строкой в ответ, ход не повторяем
        status.say(ctx, c.to, f"не прикладываю: {e}")
        return {"refused": str(e)[:200]}


def _check_fix(ctx, c) -> str:
    """Правка — только в моём MR (fail-closed: mine должен быть True)."""
    mr = c.tgt.get("mr")
    if mr is not None and mr.get("mine") is not True:
        return "правку в чужом MR не беру — это решает автор"
    return ""


def _check_describe(ctx, c) -> str:
    return "" if _describe_mr(c) else "не понял, какой MR описать — назови !N"


def _register() -> None:
    """Возможности чата. Строки промпта — config/prompts/actions.md (секция = имя возможности, step_<имя> — для
    шагов «до закрытия»); здесь — рамка, проверка, исполнитель и входы. Без inputs — доступна в MM и GitLab;
    только MM — нужен сам тред Mattermost (его сессия, пост бота наката, вложения)."""
    from orchestrator.agents.shared import capabilities as caps
    from orchestrator.agents.ride import ride_pin
    from orchestrator.agents.chat import aw, restore

    S, MM_ONLY = caps.Capability, (caps.MM,)
    for cap in (
        S("ticket", "new_ticket", _make_ticket, check=_ticket_asked, inputs=MM_ONLY),
        S("do", "task_my_ticket", _do, check=_do_asked),
        S("fix", "fix_my_mr", _take_fix, check=_check_fix),
        S("restore", "restore_file", restore.restore_in_thread, check=restore.check, inputs=(caps.GL,)),
        S("pin", "ride_pin", _take_pin, check=ride_pin.check_pin, inputs=MM_ONLY),
        S("ride_update", "ride_update", _take_ride_update, check=ride_pin.check_update, inputs=MM_ONLY),
        S("aw_task", "new_ticket", aw.take_task),
        S("aw_migrate", "task_my_ticket", aw.take_migrate),
        S("ride_check", "read", aw.take_ride_check),
        S("ride_merge", "ride_merge", _take_ride_merge, inputs=MM_ONLY),
        S("wait", "answer", lambda ctx, c: _take_wait(ctx, c, True)),
        S("unwait", "answer", lambda ctx, c: _take_wait(ctx, c, False)),
        S("pause", "mr_hold", lambda ctx, c: _take_hold(ctx, c, True)),
        S("resume", "mr_hold", lambda ctx, c: _take_hold(ctx, c, False)),
        S("close", "close_ticket", _take_close, check=_need_ticket),
        S("to_review", "ticket_status", _take_to_review, check=_need_ticket),
        S("lessons", "lessons", _take_lessons, check=_need_ticket),
        S("describe", "read", _take_describe, check=_check_describe),
        S("digest", "read", _take_digest),
        S("background", "read", _take_work, inputs=MM_ONLY),
        S("attach", "read", _take_attach, inputs=MM_ONLY),
        S("answer", "answer"),  # ответ фактами (политика act: answer) — не действие блока
    ):
        caps.register(cap)




_register()
