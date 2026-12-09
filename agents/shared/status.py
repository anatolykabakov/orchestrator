"""Ответ на просьбу: куда (адрес `to`) и как — одно сообщение демона на просьбу.

Адрес — откуда пришла просьба: тред Mattermost (`mm`), тред MR GitLab (`gl`), комментарий тикета Jira (`jira`).
Действия чата и очередь work отвечают по адресу, не зная, какой это вход.

28.11 (тред adas-aw): на одну просьбу демон писал четыре сообщения — каждый отказ действия и ответ модели отдельно,
у долгой работы ещё «Взял…» и потом «Сделал…». Теперь:
- begin — 👀 на просьбе (видно, что взята, ещё до ответа);
- пока идёт ход, строки действий (say: отказы, «взял правку», ошибки) не публикуются — копятся;
- finish — ответ модели и строки действий ОДНИМ сообщением, 👀 → ✅ / ❌;
- ход поставил работу в очередь (pending) — его ответ («Взял в работу: …») запоминается, 👀 остаётся; итог работы —
  тот же finish: ЭТО ЖЕ сообщение правится на результат.
Удалять посты наша учётка не может (403) — поэтому без заглушки «Смотрю…», и итог долгой работы — правкой «Взял…».
Реакции и правка — любезность: сбой пишется в лог и просьбу не роняет. Состояние — в ledger (chat.ack.<ключ>),
чтобы его нашла очередь work в другом прогоне.
"""

from __future__ import annotations

import json
import os

ACK = "chat.ack."
RESULT = "chat.result."  # нота итога просьбы: следующие итоги той же просьбы и строка CI — правкой в неё
RESULT_TTL_S = 12 * 3600
EYES, DONE, FAIL = "eyes", "white_check_mark", "x"
_TURN: dict[str, dict] = {}  # ключ просьбы → {"notes": [...], "pending": bool, "files": [пути]} — ход в этом процессе


# --- адрес -----------------------------------------------------------------------------------------------------------
def mm(msg: dict) -> dict:
    """Тред Mattermost: пост просьбы."""
    return {"mm": {k: msg.get(k) for k in ("post_id", "channel_id", "root_id", "thread", "author", "text")}}


def gl(mr_id: str, thread: str, seen: str = "") -> dict:
    """Тред MR GitLab. seen — ключ дедупа glc реплики-команды (done помечает её обработанной)."""
    return {"gl": {"mr": mr_id, "thread": thread, **({"seen": seen} if seen else {})}}


def jira(key: str, c: dict) -> dict:
    """Комментарий тикета Jira (ответ — комментарием с упоминанием автора)."""
    return {
        "jira": {
            "key": key,
            **{k: c.get(k) for k in ("id", "author", "login", "mine")},
            "body": (c.get("body") or "")[:300],
        }
    }


def key(to: dict) -> str:
    """Ключ просьбы: состояние ответа, очередь, дедуп."""
    if "mm" in to:
        return to["mm"].get("post_id") or ""
    if "gl" in to:
        return f"gl:{to['gl']['mr']}#{to['gl']['thread']}"
    return f"jira:{to['jira']['key']}#{to['jira'].get('id', '')}"


def request_key(to: dict) -> str:
    """Ключ самой просьбы (очередь, дедуп): пост MM, реплика-команда GitLab (seen), комментарий Jira."""
    if "gl" in to and to["gl"].get("seen"):
        return to["gl"]["seen"]
    return key(to)


def who(to: dict) -> str:
    v = next(iter(to.values()))
    return v.get("author") or v.get("login") or "владельца"


def where(to: dict) -> str:
    if "jira" in to:
        return f"Jira {to['jira']['key']}"
    if "gl" in to:
        return f"тред {to['gl']['mr']}"
    return "тред MM"


def link(ctx, to: dict, url: str = "") -> str:
    """Markdown-ссылка на просьбу — для строк мне: пост MM, тред MR (url — веб-адрес MR), комментарий Jira."""
    if "mm" in to:
        from orchestrator.agents.shared.act import thread_link

        return thread_link(ctx, to["mm"])
    if "gl" in to:
        return f"[тред {to['gl']['mr']}]({url})"
    from orchestrator.agents.jira.comments import url as _url

    return f"[{to['jira']['key']}]({_url(to['jira']['key'])})"


# --- каналы: как написать, поправить и отметить реакцией ---------------------------------------------------------------
class _MM:
    def __init__(self, ctx, to):
        self.ctx, self.m, self.api = ctx, to["mm"], ctx.services.mattermost

    def post(self, text, files=None) -> str:
        extra = {"files": files} if files else {}
        pid = self.ctx.effect(
            "reply mattermost",
            self.m.get("post_id"),
            lambda: self.api.reply(self.m["channel_id"], text, root_id=self.m.get("root_id") or None, **extra),
            audit="mm.reply",
            detail=text[:80] + (f" (+{len(files)} влож.)" if files else ""),
        )
        return pid if isinstance(pid, str) else ""

    def edit(self, post_id, text):
        self.api.edit(post_id, text)

    def react(self, target, emoji, on=True):
        (self.api.react if on else self.api.unreact)(target, emoji)


class _GL:
    def __init__(self, ctx, to):
        self.ctx, self.g, self.api = ctx, to["gl"], ctx.services.gitlab

    def _marked(self, text):  # реплики ассистента помечены: qwen_threads не примет их за состояние треда
        mark = getattr(self.api, "AGENT_MARK", "")
        return text + ("\n\n" + mark if mark else "")

    def post(self, text, files=None) -> str:
        g = self.g
        r = self.ctx.effect(
            "gitlab_chat reply",
            f"{g['mr']}#{g['thread']}",
            lambda: self.api.reply_thread(g["mr"], g["thread"], self._marked(text), role="chat"),
            audit="gitlab_chat.reply",
            detail=text[:60],
        )
        return r if isinstance(r, str) else ""

    def edit(self, note_id, text):
        self.api.edit_note(self.g["mr"], note_id, self._marked(text), role="chat")

    def react(self, target, emoji, on=True):
        (self.api.react_note if on else self.api.unreact_note)(self.g["mr"], str(target), emoji)


def _channel(ctx, to):
    return _MM(ctx, to) if "mm" in to else _GL(ctx, to)


def _courtesy(ctx, what: str, fn):
    try:
        return fn()
    except Exception as e:  # noqa: BLE001 — реакция/правка не роняют просьбу
        ctx.log.warn(f"chat status: {what} — {type(e).__name__}: {str(e)[:120]}")
        return None


def _state(ctx, k: str) -> dict:
    try:
        return ctx.ledger.get_json(ACK + k, None) or {}
    except Exception:  # noqa: BLE001 — фейковый ledger в тестах
        return {}


def _save(ctx, k: str, st: dict) -> None:
    if hasattr(ctx.ledger, "set_state"):
        ctx.ledger.set_state(ACK + k, json.dumps(st) if st else "")


def _result(ctx, k: str) -> dict:
    """Нота итога этой просьбы ({note, body, lines: {MR: строка CI}, at}), если свежая."""
    import time

    try:
        r = ctx.ledger.get_json(RESULT + k, None) or {}
    except Exception:  # noqa: BLE001 — фейковый ledger в тестах
        return {}
    return r if r.get("note") and time.time() - float(r.get("at") or 0) < RESULT_TTL_S else {}


def _keep_result(ctx, k: str, note: str, body: str, lines: dict | None = None) -> None:
    import time

    if hasattr(ctx.ledger, "set_state") and not ctx.dry_run:
        rec = {"note": note, "body": body, "lines": lines or {}, "at": time.time()}
        ctx.ledger.set_state(RESULT + k, json.dumps(rec) if note else "")


def _render(rec: dict) -> str:
    """Текст ноты итога: итоги заданий, под ними — последняя строка CI по каждому MR."""
    return "\n\n".join([rec["body"], *(rec.get("lines") or {}).values()])


# --- ход по просьбе ----------------------------------------------------------------------------------------------------
def begin(ctx, to: dict, note: str = "") -> None:
    """Просьба взята: 👀 на ней (пост MM / нота-команда GitLab — note). Строки действий хода — в общий ответ."""
    k = key(to)
    _TURN[k] = {"notes": [], "pending": False}
    _keep_result(ctx, k, "", "")  # новая просьба в том же треде — итог не дописывается в ответ на прошлую
    target = to["mm"].get("post_id") if "mm" in to else str(note or "")
    if "jira" in to or not target or ctx.dry_run or _state(ctx, k).get("eyes"):
        return
    if _courtesy(ctx, f"👀 на {k}", lambda: _channel(ctx, to).react(target, EYES) or True):
        _save(ctx, k, {**_state(ctx, k), "note": target, "eyes": True})


def say(ctx, to: dict, text: str) -> None:
    """Строка по просьбе: во время хода — в общий ответ, иначе — отдельным сообщением."""
    t = _TURN.get(key(to))
    if t is not None:
        t["notes"].append(text.strip())
    elif "jira" in to:
        from orchestrator.agents.jira.comments import answer as _answer

        _answer(ctx, to["jira"]["key"], to["jira"], text)
    else:
        _channel(ctx, to).post(text)


def attach(ctx, to: dict, path: str) -> str:
    """Файл из var/plots (orcbags bag_plot/bag_export) — вложением в итог хода (только MM). → путь; чужой — ValueError.
    Модель путь называет, код проверяет: в тред уходит только то, что выложили наши инструменты."""
    from orchestrator.core.services.bags.plot import plots_dir

    if "mm" not in to:
        raise ValueError("вложения — только в тред Mattermost")
    root = os.path.realpath(plots_dir())
    real = os.path.realpath(os.path.expanduser(path.strip()))
    if os.path.commonpath([root, real]) != root or not os.path.isfile(real):
        raise ValueError(f"вложение только из {root} (bag_plot / bag_export): {path}")
    mb = os.path.getsize(real) / 1e6
    if mb > float(ctx.settings.get("chat.attach_max_mb", 50)):
        raise ValueError(f"{os.path.basename(real)}: {mb:.0f} МБ — больше chat.attach_max_mb, сузь окно/поля")
    files = _TURN.setdefault(key(to), {"notes": [], "pending": False}).setdefault("files", [])
    if real not in files and len(files) < 10:  # больше 10 вложений в пост Mattermost не берёт
        files.append(real)
    return real


def pending(to: dict) -> None:
    """Итог придёт позже (работа в очереди, фон стенда): ответ хода станет «Взял в работу», 👀 остаётся."""
    if key(to) in _TURN:
        _TURN[key(to)]["pending"] = True


def addresses(payload: dict) -> list[dict]:
    """Адреса ответа задания очереди: свой (to) и у пунктов (items[].to)."""
    out = [it["to"] for it in (payload or {}).get("items") or [] if it.get("to")]
    return out + ([payload["to"]] if (payload or {}).get("to") else [])


def finish(ctx, to: dict, text: str, ok: bool = True, quiet: bool = False) -> int:
    """Итог хода/работы одним сообщением. → длина ответа.
    Ход поставил работу — ответ новым сообщением («Взял в работу…»), запомнен, 👀 остаётся.
    Итог работы, когда «Взял…» есть, — правка его на результат; иначе — новое сообщение; 👀 → ✅ / ❌."""
    k = key(to)
    turn = _TURN.pop(k, None)
    notes = [n for n in (turn or {}).get("notes", []) if n]
    files = (turn or {}).get("files") or []
    body = "\n\n".join(x for x in [(text or "").strip(), "\n".join(notes)] if x)
    if "jira" in to:
        if body:
            say(ctx, to, body)
        return len(body)
    st = _state(ctx, k)
    ch = _channel(ctx, to)
    target = st.get("note") or (to["mm"].get("post_id") if "mm" in to else "")  # на чём 👀
    if not body and not files and quiet:  # сказать нечего (упоминание: работа в очереди / к владельцу)
        if not (turn and turn["pending"]) and st and not ctx.dry_run:
            if st.get("eyes"):
                _courtesy(ctx, "снять 👀", lambda: ch.react(target, EYES, on=False))
            _save(ctx, k, {})
        return 0
    body = (body or ("📎" if files else "(пустой ответ — переспроси)"))[: ctx.settings.get("chat.max_reply_chars", 8000)]
    if turn and turn["pending"]:
        new = ch.post(body, files)
        if new and not ctx.dry_run:
            _save(ctx, k, {**st, "ack": new})
        _keep_result(ctx, k, "", "")
        return len(body)
    edited = False
    rec = {} if files else _result(ctx, k)
    if st.get("ack") and not ctx.dry_run:
        # к правке вложение не добавить — с файлами итог новым сообщением, «взял» указывает на него
        say_ = "итог — ниже ↓" if files else body
        edited = bool(_courtesy(ctx, "«взял» → итог", lambda: ch.edit(st["ack"], say_) or True)) and not files
        if edited:
            _keep_result(ctx, k, st["ack"], body)
    elif rec and not ctx.dry_run:
        # 08.12 tsr!82: одна просьба — два задания (tlr и adcu), итог второго шёл новой нотой; дописываем в ноту первого
        rec = {**rec, "body": f"{rec['body']}\n\n{body}"}
        edited = bool(_courtesy(ctx, "итог → в ноту просьбы", lambda: ch.edit(rec["note"], _render(rec)) or True))
        if edited:
            _keep_result(ctx, k, rec["note"], rec["body"], rec.get("lines"))
    if not edited:
        new = ch.post(body, files)
        if new and not files:
            _keep_result(ctx, k, new, body)
    if st and not ctx.dry_run:
        if st.get("eyes"):
            _courtesy(ctx, "итог-реакция", lambda: ch.react(target, DONE if ok else FAIL))
            _courtesy(ctx, "снять 👀", lambda: ch.react(target, EYES, on=False))
        _save(ctx, k, {})
    return len(body)


def remember_ack(ctx, to: dict, note_id: str) -> None:
    """Своё «Взял…», отправленное мимо хода (триаж: «Взял: правки в другие MR»), — итог работы поправит его."""
    if note_id and not ctx.dry_run:
        _save(ctx, key(to), {**_state(ctx, key(to)), "ack": str(note_id)})
        _keep_result(ctx, key(to), "", "")  # новая просьба — свой итог


def update(ctx, to: dict, line: str, tag: str = "") -> None:
    """Строка о ходе уже сделанной просьбы (итог CI по MR tag): правкой в ноту итога, новая строка того же tag заменяет
    прошлую — тред не растёт (08.12 tsr!82: «Сделал» + «CI зелёный» + «Сделал» + «CI красный» — четыре ноты на одну
    просьбу). Ноты итога нет / правка не прошла — отдельным сообщением."""
    k = key(to)
    rec = {} if "jira" in to or ctx.dry_run else _result(ctx, k)
    if rec:
        rec = {**rec, "lines": {**(rec.get("lines") or {}), tag: line}}
        if _courtesy(ctx, "строка → в ноту итога", lambda: _channel(ctx, to).edit(rec["note"], _render(rec)) or True):
            _keep_result(ctx, k, rec["note"], rec["body"], rec["lines"])
            return
    say(ctx, to, line)


def drop(to: dict) -> None:
    """Ход сорвался и повторится: копленное не публикуем, 👀 остаётся."""
    _TURN.pop(key(to), None)


def done(ctx, to: dict) -> None:
    """Просьба обработана — повтор хода её не возьмёт (и не повторит уже сделанное действие)."""
    from orchestrator.agents.shared import inbox

    if "mm" in to:
        inbox.mark(ctx, "chat", to["mm"]["post_id"])
    elif "gl" in to and to["gl"].get("seen"):
        inbox.mark(ctx, "glc", to["gl"]["seen"])
