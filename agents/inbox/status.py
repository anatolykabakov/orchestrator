"""Где запрос из Mattermost: одно сообщение демона в треде (по мотивам Ack в atom-orchestra, kit/chat/status.py).

28.11 (тред adas-aw): на одну просьбу демон писал четыре сообщения — каждый отказ действия («не делаю…»,
«не беру…») и ответ модели отдельно, у долгой работы ещё «Взял…» и потом «Сделал…». Теперь:
- begin — 👀 на запросе (видно, что взят, ещё до ответа);
- пока идёт ход, строки действий (_send: отказы, «взял правку», ошибки) не публикуются — копятся (note);
- finish — ответ модели и строки действий ОДНИМ новым сообщением (уведомление приходит), 👀 → ✅ / ❌;
- ход поставил работу в очередь (queue.enqueue → pending) — его ответ («Взял в работу: …») запоминается, 👀 остаётся;
  итог работы (act / run_queued / mm_work) — тот же finish: ЭТО ЖЕ сообщение правится на результат, 👀 → ✅ / ❌.
Удалять посты наша учётка в Mattermost не может (403) — поэтому без заглушки «Смотрю…» (в orchestra её удаляет
бот-аккаунт) и итог долгой работы — правкой «Взял…», а не новым постом. Реакции и правка — любезность: сбой
пишется в лог и запрос не роняет. Состояние — в ledger (chat.ack.<post>), чтобы его нашла очередь work.
"""

from __future__ import annotations

ACK = "chat.ack."
EYES, DONE, FAIL = "eyes", "white_check_mark", "x"
_TURN: dict[str, dict] = {}  # post_id → {"notes": [...], "pending": bool, "files": [пути]} — ход в этом процессе


def _pid(msg: dict) -> str:
    return (msg or {}).get("post_id", "") or ""


def _mm(ctx):
    return ctx.services.mattermost


def _courtesy(ctx, what: str, fn):
    try:
        return fn()
    except Exception as e:  # noqa: BLE001 — реакция/заглушка не роняют запрос
        ctx.log.warn(f"chat status: {what} — {type(e).__name__}: {str(e)[:120]}")
        return None


def _state(ctx, pid: str) -> dict:
    try:
        return ctx.ledger.get_json(ACK + pid, None) or {}
    except Exception:  # noqa: BLE001 — фейковый ledger в тестах
        return {}


def _save(ctx, pid: str, st: dict) -> None:
    import json

    if hasattr(ctx.ledger, "set_state"):
        ctx.ledger.set_state(ACK + pid, json.dumps(st) if st else "")


def _post(ctx, msg: dict, text: str, files: list | None = None) -> str:
    """Сообщение в тред запроса (шлюз эффекта: dry → лог) → id поста ('' — не узнали). files — пути вложений."""
    mm = _mm(ctx)
    extra = {"files": files} if files else {}
    pid = ctx.effect(
        "reply mattermost",
        _pid(msg),
        lambda: mm.reply(msg["channel_id"], text, root_id=msg.get("root_id") or None, **extra),
        audit="mm.reply",
        detail=text[:80] + (f" (+{len(files)} влож.)" if files else ""),
    )
    return pid if isinstance(pid, str) else ""


def begin(ctx, msg: dict) -> None:
    """Запрос взят: 👀. Строки действий хода — в общий ответ (note)."""
    pid = _pid(msg)
    if not pid:
        return
    _TURN[pid] = {"notes": [], "pending": False}
    mm = _mm(ctx)
    if ctx.dry_run or _state(ctx, pid).get("eyes"):
        return
    _courtesy(ctx, f"👀 на {pid}", lambda: mm.react(pid, EYES))
    _save(ctx, pid, {**_state(ctx, pid), "eyes": True})


def note(ctx, msg: dict, text: str) -> bool:
    """Строка действия во время хода — в общий ответ, не отдельным сообщением. False — хода нет (шлём сразу)."""
    t = _TURN.get(_pid(msg))
    if t is None:
        return False
    t["notes"].append(text.strip())
    return True


def attach(ctx, msg: dict, path: str) -> str:
    """Файл из var/plots (orcbags bag_plot/bag_export) — вложением в итог хода. → путь; чужой путь — ValueError.
    Модель путь называет, код проверяет: в тред уходит только то, что выложили наши инструменты."""
    import os

    from orchestrator.services.bags.plot import plots_dir

    root = os.path.realpath(plots_dir())
    real = os.path.realpath(os.path.expanduser(path.strip()))
    if os.path.commonpath([root, real]) != root or not os.path.isfile(real):
        raise ValueError(f"вложение только из {root} (bag_plot / bag_export): {path}")
    mb = os.path.getsize(real) / 1e6
    if mb > float(ctx.settings.get("chat.attach_max_mb", 50)):
        raise ValueError(f"{os.path.basename(real)}: {mb:.0f} МБ — больше chat.attach_max_mb, сузь окно/поля")
    files = _TURN.setdefault(_pid(msg), {"notes": [], "pending": False}).setdefault("files", [])
    if real not in files and len(files) < 10:  # больше 10 вложений в пост Mattermost не берёт
        files.append(real)
    return real


def pending(payload: dict) -> None:
    """Ход поставил работу в очередь (queue.enqueue): итог придёт позже — заглушка станет «Взял в работу»."""
    for pid in _posts_of(payload):
        if pid in _TURN:
            _TURN[pid]["pending"] = True


def _posts_of(payload: dict) -> set[str]:
    out = {payload.get("post_id", "")} if isinstance(payload, dict) else set()
    for it in (payload or {}).get("items") or []:
        to = (it or {}).get("to") or {}
        out.add((to.get("mm") or {}).get("post_id", ""))
        if to.get("gl"):
            out.add(gl_key(to["gl"].get("mr", ""), to["gl"].get("thread", "")))
    return {p for p in out if p}


def finish(ctx, msg: dict, text: str, ok: bool = True, quiet: bool = False) -> int:
    """Итог хода/работы одним сообщением. → длина ответа.
    Ход поставил работу — ответ хода новым сообщением («Взял в работу…»), запомнен, 👀 остаётся.
    Итог работы, когда «Взял…» есть, — правка его на результат; иначе — новое сообщение; 👀 → ✅ / ❌."""
    pid = _pid(msg)
    turn = _TURN.pop(pid, None)
    notes = [n for n in (turn or {}).get("notes", []) if n]
    files = (turn or {}).get("files") or []
    body = "\n\n".join(x for x in [(text or "").strip(), "\n".join(notes)] if x)
    if not body and not files and quiet:  # сказать в тред нечего (упоминание: работа в очереди / к владельцу)
        st = _state(ctx, pid) if pid else {}
        if not (turn and turn["pending"]) and st and not ctx.dry_run:
            if st.get("eyes") and hasattr(_mm(ctx), "unreact"):
                _courtesy(ctx, "снять 👀", lambda: _mm(ctx).unreact(pid, EYES))
            _save(ctx, pid, {})
        return 0
    body = body or ("📎" if files else "(пустой ответ — переспроси)")
    body = body[: ctx.settings.get("chat.max_reply_chars", 8000)]
    st = _state(ctx, pid) if pid else {}
    mm = _mm(ctx)
    if turn and turn["pending"]:
        new = _post(ctx, msg, body, files)
        if new and not ctx.dry_run:
            _save(ctx, pid, {**st, "ack": new})
        return len(body)
    edited = False
    if st.get("ack") and not ctx.dry_run:
        # к правке вложение не добавить — с файлами итог новым сообщением, «взял» указывает на него
        say = "итог — ниже ↓" if files else body
        edited = bool(_courtesy(ctx, "«взял» → итог", lambda: mm.edit(st["ack"], say) or True)) and not files
    if not edited:
        _post(ctx, msg, body, files)
    if st and not ctx.dry_run:
        if st.get("eyes"):
            _courtesy(ctx, "итог-реакция", lambda: mm.react(pid, DONE if ok else FAIL))
            _courtesy(ctx, "снять 👀", lambda: mm.unreact(pid, EYES))
        _save(ctx, pid, {})
    return len(body)


def drop(msg: dict) -> None:
    """Ход сорвался и повторится: копленное не публикуем, заглушка и 👀 остаются (как в orchestra)."""
    _TURN.pop(_pid(msg), None)


def active(msg: dict) -> bool:
    return _pid(msg) in _TURN


# --- треды @qwen в GitLab MR: то же, реакции — award emoji на ноте-команде, «взял…» — правка своей ноты ---------
def gl_key(mr_id: str, thread: str) -> str:
    return f"gl:{mr_id}#{thread}"


def begin_gl(ctx, mr_id: str, thread: str, note_id) -> None:
    """Команда @qwen взята: 👀 на ноте-команде."""
    key = gl_key(mr_id, thread)
    _TURN[key] = {"notes": [], "pending": False}
    gl = ctx.services.gitlab
    if ctx.dry_run or not note_id or _state(ctx, key).get("eyes"):
        return
    if _courtesy(ctx, f"👀 на {key}", lambda: gl.react_note(mr_id, str(note_id), EYES) or True):
        _save(ctx, key, {**_state(ctx, key), "note": str(note_id), "eyes": True})


def watch_gl(mr_id: str, thread: str) -> None:
    """Итог придёт позже (стенд/A/B в фоне — bg_watch): ответ хода станет «взял…», 👀 остаётся."""
    t = _TURN.get(gl_key(mr_id, thread))
    if t is not None:
        t["pending"] = True


def finish_gl(ctx, mr_id: str, thread: str, text: str, ok: bool = True) -> int:
    """Ответ в тред MR одной нотой (с AGENT_MARK). Ход поставил работу — нота запомнена, 👀 остаётся; итог работы —
    правка этой ноты; 👀 → ✅ / ❌."""
    key = gl_key(mr_id, thread)
    turn = _TURN.pop(key, None)
    gl = ctx.services.gitlab
    mark = getattr(gl, "AGENT_MARK", "")
    body = (text or "").strip() or "(пустой ответ — переспроси)"
    out = body + ("\n\n" + mark if mark else "")
    st = _state(ctx, key)

    def post() -> str:
        r = ctx.effect(
            "gitlab_chat reply",
            f"{mr_id}#{thread}",
            lambda: gl.reply_thread(mr_id, thread, out, role="chat"),
            audit="gitlab_chat.reply",
            detail=body[:60],
        )
        return r if isinstance(r, str) else ""

    if turn and turn["pending"]:
        new = post()
        if new and not ctx.dry_run:
            _save(ctx, key, {**st, "ack": new})
        return len(body)
    edited = False
    if st.get("ack") and not ctx.dry_run:
        edited = bool(_courtesy(ctx, "«взял» → итог", lambda: gl.edit_note(mr_id, st["ack"], out, role="chat") or True))
    if not edited:
        post()
    if st and not ctx.dry_run:
        if st.get("eyes") and st.get("note"):
            _courtesy(ctx, "итог-реакция", lambda: gl.react_note(mr_id, st["note"], DONE if ok else FAIL))
            _courtesy(ctx, "снять 👀", lambda: gl.unreact_note(mr_id, st["note"], EYES))
        _save(ctx, key, {})
    return len(body)
