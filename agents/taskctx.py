"""Задача = сессия: тикет (ADAS-NNNNN) — ключ сессии opencode (кросс-репо единица).

Здесь определение тикета и хелперы сессии задачи: ключ, тёплый/холодный старт (бриф для
восстановления контекста), дельта «что изменилось с прошлого хода», ход кодера с повтором.
Дизайн — docs/task_session_plan.md.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile

from ..services import checkout_path

# ссылка на MR: 'group/proj!iid' или gitlab-URL /merge_requests/<iid>
_MR_REF = re.compile(r"[\w./-]+![0-9]+")
_MR_URL = re.compile(r"https?://\S+/-/merge_requests/\d+")


def parent_ticket(mr: dict) -> str:
    """ADAS-NNNNN из ветки/заголовка MR — ключ сессии задачи (кросс-репо единица)."""
    for s in (mr.get("branch", ""), mr.get("title", "")):
        m = re.search(r"ADAS-\d+", s or "")
        if m:
            return m.group(0)
    return ""


def resolve_ticket(ctx, text: str, mr: dict | None = None) -> str:
    """Тикет для произвольного сообщения: явный MR → ADAS-NNNNN в тексте → ссылка на MR."""
    if mr:
        t = parent_ticket(mr)
        if t:
            return t
    m = re.search(r"ADAS-\d+", text or "")
    if m:
        return m.group(0)
    gl = ctx.services.gitlab
    ref = _MR_URL.search(text or "") or _MR_REF.search(text or "")
    if ref and hasattr(gl, "get_mr"):
        try:
            got = gl.get_mr(ref.group(0))
            if got:
                return parent_ticket(got)
        except Exception:  # noqa: BLE001
            pass
    return ""


# ---------------------------------------------------------------------------
# Задача = одна сессия opencode (docs/task_session_plan.md)
# Сессия по тикету живёт в общем каталоге реп (workspace, ~/atom): opencode после резюма работает
# в каталоге, где сессия создана, поэтому cwd у всех ходов задачи один. Роль хода — через --agent.
# ---------------------------------------------------------------------------
READER, CODER = "orc-reader", "orc-coder"
DEV = "orc-dev"  # fix_comments: читает код (read/grep/git на чтение), правит, MCP

_FRESHENED: set = set()  # (run_id, key): --fresh срабатывает один раз на ключ за прогон

# Резюм сессии в новом процессе opencode: Code Mode стартует ход без MCP-инструментов прошлого хода и
# пишет модели «tools.orcgitlab.* no longer available, must not be called» — ложь: MCP подключён, вызовы
# через execute работают (проверено на qwen). Без этой пометки qwen честно не вызывает и отвечает по памяти.
# Промпт со своим абзацем про инструменты вставляет TOOLS_RESUME в него; без такого абзаца — tools_note().
TOOLS_RESUME = (
    "Вызов — через execute; «no longer available / must not be called» в начале хода — "
    "артефакт продолжения сессии, не запрет."
)
TOOLS_NOTE = f"ИНСТРУМЕНТЫ: tools.orcgitlab.* (GitLab/Jira). {TOOLS_RESUME}\n\n"


def tools_note(sid: str) -> str:
    """Пометка про инструменты для хода, продолжающего сессию (sid непустой), если в промпте нет
    своего абзаца про инструменты."""
    return TOOLS_NOTE if sid else ""


CODER_NUDGE = (
    "Ты не внёс ни одной правки. Хватит разведки: внеси правку СЕЙЧАС инструментом edit/write "
    "в каталоге {repo_dir}/ по задаче выше и остановись (не коммить). Если правка невозможна без "
    "решения человека — одной строкой скажи почему."
)


def workspace(ctx) -> str:
    """Общий каталог реп — cwd всех сессий задач."""
    return os.path.realpath(os.path.expanduser(ctx.settings.get("workspace", "~/atom")))


def repo_dir(ctx, path: str) -> str:
    """Каталог репы относительно workspace — для промпта («правь только в local_map_builder/»)."""
    rel = os.path.relpath(os.path.realpath(path), workspace(ctx))
    return path if rel.startswith("..") else rel


def repo_dir_for(ctx, project: str) -> str:
    return repo_dir(ctx, checkout_path(ctx.settings, project))


def session_key(mr: dict | None = None, ticket: str = "") -> str:
    """Ключ сессии задачи в ledger. Свой MR/тикет → по тикету; чужой MR или без тикета → по MR."""
    t = ticket or (parent_ticket(mr) if mr else "")
    if t and not (mr is not None and mr.get("mine") is False):
        return f"opencode.session.{t}"
    return "opencode.session.mr-" + re.sub(r"[^\w.-]+", "-", (mr or {}).get("id", "unknown"))


def _tk(key: str) -> str:
    return key.removeprefix("opencode.session.")


def tracedir(ctx) -> str:
    return os.path.join(os.path.dirname(ctx.ledger.path), "traces")


def lockdir(ctx) -> str:
    base = os.path.dirname(ctx.ledger.path)
    return os.path.join(base if base else tempfile.gettempdir(), "locks")


def _fresh_requested(ctx, key: str) -> bool:
    if not (os.environ.get("ORC_SESSION_FRESH") == "1" or ctx.settings.get("session.fresh")):
        return False
    mark = (getattr(ctx, "run_id", ""), key)
    if mark in _FRESHENED:
        return False  # уже начали заново в этом прогоне — дальше резюмим новую
    _FRESHENED.add(mark)
    return True


def task_session(ctx, key: str) -> str:
    """Тёплый sid (есть в ledger и opencode его знает) или '' — тогда старт холодный."""
    if _fresh_requested(ctx, key):
        return ""
    sid = ctx.ledger.get_state(key, "") or ""
    if not sid.startswith("ses_"):
        return ""
    return sid if ctx.services.opencode.session_exists(sid, workspace(ctx)) else ""


def save_session(ctx, key: str, sid: str, tag: str) -> None:
    """sid → ledger (резюм + ручное `opencode -s <sid>`) и человекочитаемый транскрипт в traces."""
    if not sid:
        return
    ctx.ledger.set_state(key, sid)
    ctx.services.opencode.dump_session(
        sid, workspace(ctx), os.path.join(tracedir(ctx), f"oc-{tag}-{ctx.run_id}.md")
    )


def mark_seen(ctx, key: str, mr_id: str, sha: str) -> None:
    """Последний head MR, который знает сессия (после нашего пуша или показа дельты)."""
    if sha and not ctx.dry_run:
        ctx.ledger.set_state(f"task.{_tk(key)}.seen.{mr_id}", sha)


def delta_note(ctx, key: str, mr: dict) -> str:
    """Строка «в ветке появились коммиты не от тебя», если head MR ушёл с того, что видела сессия."""
    seen = ctx.ledger.get_state(f"task.{_tk(key)}.seen.{mr['id']}", "") or ""
    sha = mr.get("sha", "")
    if not (seen and sha and seen != sha):
        return ""
    return (
        f"С прошлого твоего хода в ветке {mr.get('branch', '')} ({mr['id']}) появились коммиты "
        f"не от тебя ({seen[:8]}..{sha[:8]}). Прежде чем опираться на память о коде, сверься с "
        "mr_diff / файлами в изменённых местах.\n\n"
    )


def task_brief(ctx, ticket: str, mr: dict | None = None) -> str:
    """Самодостаточный промпт восстановления контекста (холодный старт): факты и указатели
    детерминированно, код/дифф агент дособирает сам."""
    gl = ctx.services.gitlab
    if mr is not None and mr.get("mine") is False:  # чужой MR (fix_pipeline --mr)
        head = (
            f"Ты C++ разработчик ADAS. Тебя попросили довести чужой MR {mr['id']}. Разберись, что "
            "и зачем в нём сделано — дальше в этой сессии по нему придут действия (починка CI)."
        )
    else:
        who = f"задачи {ticket}" if ticket else f"MR {(mr or {}).get('id', '')}"
        head = (
            f"Ты C++ разработчик ADAS, автор {who} и её MR. Раньше ты работал над ней в другой "
            "сессии; её истории у тебя нет. Восстанови контекст задачи — дальше в этой сессии по "
            "ней придут действия (ответы на ревью, починка CI)."
        )
    out = [head]
    if ticket:
        row = {}
        try:
            rows = ctx.services.jira.search(f"key = {ticket}") if ctx.services.jira else []
            row = rows[0] if rows else {}
        except Exception as e:  # noqa: BLE001 — нет Jira: агент сам сходит jira_search
            ctx.log.info(f"brief {ticket}: jira недоступна ({type(e).__name__})")
        body = f"{ticket}: {row.get('summary', '')}\n{row.get('description', '')}".strip()
        out.append("# ЗАДАЧА\n" + (body if row else f"{ticket} (текст возьми через jira_search)"))
    mrs = []
    try:
        mrs = list(gl.mrs_for_ticket(ticket)) if ticket else []
    except Exception:  # noqa: BLE001
        mrs = []
    if mr and mr["id"] not in {m.get("id") for m in mrs}:
        mrs.insert(0, mr)
    if mrs:
        out.append(
            "# MR ЗАДАЧИ (1 задача × 1 репо = 1 MR)\n"
            + "\n".join(
                f"- {m['id']} · ветка {m.get('branch', '')} · каталог "
                f"{repo_dir_for(ctx, m.get('project', ''))}/ · {m.get('web_url', '')}"
                for m in mrs
            )
        )
    if mr and mr.get("description"):
        out.append(f"# ОПИСАНИЕ {mr['id']}\n{mr['description'][:3000]}")
    done = [t for t in (mr or {}).get("threads", []) if t.get("resolved")]
    if done:
        out.append(
            "# УЖЕ ОБСУЖДЁННОЕ В РЕВЬЮ (закрытые треды)\n"
            + "\n".join(
                f"- {t.get('path', '')}:{t.get('line', 0)} «{t.get('text', '')[:200]}»"
                for t in done[:20]
            )
        )
    out.append(
        f"# ГДЕ КОД\ncwd — общий каталог реп ({workspace(ctx)}). Локальный чекаут может стоять НЕ на "
        "ветке MR: код MR смотри через mr_diff и gitlab_file/gitlab_grep с ref=<ветка MR>; "
        "локальные файлы — для окружения и зависимостей."
    )
    out.append(
        "# СБОР КОНТЕКСТА (кратко, ничего не правь)\n"
        "1. mr_diff по каждому MR задачи — что именно изменено.\n"
        "2. mr_discussions по каждому MR — что обсуждали с ревьюерами и что ты отвечал;\n"
        "   jira_issue — комментарии тикета.\n"
        "3. Прочитай изменённые места и их ближайшие зависимости.\n"
        "4. Тикет ссылается на другие задачи — jira_search.\n"
        "Закончи блоком:\n=== context ===\n<10–15 строк: что сделано в задаче, ключевые решения и "
        "почему, что не сделано/осталось>"
    )
    return "\n\n".join(out)


def open_task_session(
    ctx,
    key: str,
    ticket: str,
    mr: dict | None,
    tag: str,
    *,
    sid: str | None = None,
    timeout: int | None = None,
) -> tuple[str, str]:
    """Сессия задачи для хода юзкейса → (sid, префикс промпта).
    Тёплая: sid + дельта «что изменилось с прошлого хода». Холодная: отдельный ход восстановления
    контекста (orc-reader) → чекпоинт === context === в ledger. Не вышло — sid '' и бриф префиксом.
    sid — уже вычисленный task_session (не звать второй раз: --fresh срабатывает однократно).
    """
    sid = task_session(ctx, key) if sid is None else sid
    if sid:
        note = delta_note(ctx, key, mr) if mr else ""
        if mr:
            mark_seen(ctx, key, mr["id"], mr.get("sha", ""))
        return sid, note
    brief = task_brief(ctx, ticket, mr)
    final, sid = ctx.services.opencode.run(
        brief,
        cwd=workspace(ctx),
        agent=READER,
        timeout=timeout,
        stream_path=os.path.join(tracedir(ctx), f"oc-context-{ctx.run_id}.jsonl"),
    )
    if not sid:
        return "", brief + "\n\n"
    save_session(ctx, key, sid, "context")
    ctx.ledger.audit("session.bootstrap", key, "ok", sid, run_id=ctx.run_id)
    m = re.search(r"===\s*context\s*===\s*(.+)", final or "", re.S)
    if m:
        ctx.ledger.set_state(f"task.{_tk(key)}.context", m.group(1).strip()[:4000])
    if mr:
        mark_seen(ctx, key, mr["id"], mr.get("sha", ""))
    return sid, ""


def _has_changes(path: str) -> bool:
    r = subprocess.run(["git", "-C", path, "status", "--porcelain"], capture_output=True, text=True)
    return bool(r.stdout.strip())


def coder_turn(ctx, prompt: str, *, key: str, sid: str, repo_path: str, tag: str):
    """Ход правки в сессии задачи (orc-coder, cwd=workspace) → (final, sid).
    Резюм на qwen бывает уходит в разведку без правок → один повтор с жёстким «правь сейчас»."""
    oc, ws, td = ctx.services.opencode, workspace(ctx), tracedir(ctx)
    final, new = oc.run(
        tools_note(sid) + prompt,
        cwd=ws,
        resume=sid,
        agent=CODER,
        stream_path=os.path.join(td, f"oc-{tag}-{ctx.run_id}.jsonl"),
    )
    sid = new or sid
    if sid and not _has_changes(repo_path):
        ctx.log.info(f"{tag}: ход без правок — повтор с «правь сейчас»")
        again, new = oc.run(
            CODER_NUDGE.format(repo_dir=repo_dir(ctx, repo_path)),
            cwd=ws,
            resume=sid,
            agent=CODER,
            stream_path=os.path.join(td, f"oc-{tag}-retry-{ctx.run_id}.jsonl"),
        )
        final, sid = again or final, new or sid
    save_session(ctx, key, sid, tag)
    return final, sid
