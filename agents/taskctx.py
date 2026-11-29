"""Задача = сессия: тикет (ADAS-NNNNN) — ключ сессии opencode (кросс-репо единица).

Здесь определение тикета и хелперы сессии задачи: ключ, тёплый/холодный старт (бриф для
восстановления контекста), дельта «что изменилось с прошлого хода», ход кодера с повтором.
Дизайн — docs/archive/task_session_plan.md.
"""

from __future__ import annotations

from orchestrator import paths
import json
import os
import re
import tempfile
import time

from orchestrator.services.vcs.repo import checkout_path
from orchestrator.agents import prompts
from orchestrator.services.vcs.repo import git as run_git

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
# Задача = одна сессия opencode (docs/archive/task_session_plan.md)
# Сессия по тикету живёт в общем каталоге реп (workspace, ~/atom): opencode после резюма работает
# в каталоге, где сессия создана, поэтому cwd у всех ходов задачи один. Роль хода — через --agent.
# ---------------------------------------------------------------------------
READER = "orc-reader"
DEV = "orc-dev"  # правки (gitlab_comments, task, fix_pipeline): читает код, git на чтение, MCP, правит

_FRESHENED: set = set()  # (run_id, key): --fresh срабатывает один раз на ключ за прогон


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


def engine(ctx, usecase: str):
    """Движок ходов юзкейса (тонкий роутер): settings engines.<юзкейс> → engines.default →
    opencode. Юзкейс целиком на одном движке — сессия задачи не переходит между движками."""
    name = ctx.settings.get(f"engines.{usecase}") or ctx.settings.get("engines.default") or "opencode"
    return getattr(ctx.services, str(name), None) or ctx.services.opencode


def _eng(ctx, eng):
    return eng if eng is not None else ctx.services.opencode


def ekey(eng, key: str) -> str:
    """Ключ сессии в ledger у движка: opencode.session.X → claude.session.X (сессии не смешиваются)."""
    name = getattr(eng, "name", "opencode")
    return key if name == "opencode" else key.replace("opencode.session.", f"{name}.session.", 1)


def resumed(eng, sid: str) -> str:
    """sid для пометки «инструменты при резюме»: нужна только opencode (артефакт Code Mode)."""
    return sid if getattr(eng, "name", "opencode") == "opencode" else ""


# 80% окна модели (262 144, opencode.json): 27.11 — 130 тыс. (51%) ротировало рано, сессия теряла рабочий контекст
# задолго до исчерпания; сжатие (compacted) по-прежнему ротирует сразу
ROTATE_TOKENS = 210_000  # было: аудит сессий 21.11 — история 85% контекста, на 150 тыс.+ шаг вдвое медленнее, сжатия


def _size(ctx, sid: str) -> dict:
    try:
        return ctx.ledger.get_json(f"session.ctx.{sid}", {})
    except ValueError:
        return {}


def task_session(ctx, key: str, eng=None) -> str:
    """Тёплый sid (есть в ledger и движок его знает) или '' — тогда старт холодный. Разрослась (контекст последнего
    хода ≥ session.rotate_tokens или было сжатие) — ротация: старой сессии ход «передай дела», итог — в карточку
    задачи, старт новой (вызывается на старте цепочки ходов — внутри цепочки сессия одна)."""
    eng = _eng(ctx, eng)
    k = ekey(eng, key)
    if _fresh_requested(ctx, k):
        return ""
    sid = ctx.ledger.get_state(k, "") or ""
    if not (sid and eng.session_exists(sid, workspace(ctx))):
        return ""
    size = _size(ctx, sid)
    limit = int(ctx.settings.get("session.rotate_tokens", ROTATE_TOKENS) or 0)
    if limit and (_peak(size) >= limit or size.get("compacted")):
        return rotate(ctx, key, sid, eng, size)
    return sid


def needs_rotation(ctx, key: str, eng=None) -> bool:
    """Сессия задачи разрослась (следующий ход задачи начнётся с ротации)."""
    eng = _eng(ctx, eng)
    sid = ctx.ledger.get_state(ekey(eng, key), "") or ""
    if not sid:
        return False
    size = _size(ctx, sid)
    limit = int(ctx.settings.get("session.rotate_tokens", ROTATE_TOKENS) or 0)
    return bool(limit and (_peak(size) >= limit or size.get("compacted")))


def rotate(ctx, key: str, sid: str, eng, size: dict) -> str:
    """Передача дел: короткий ход в старой сессии → «=== handoff ===» в units (handoff), старая сессия — под
    <key>#prev (подключиться руками), ключ задачи очищен → '' (холодный старт с брифом и передачей дел)."""
    from orchestrator.services import units

    why = f"контекст {_peak(size)} ток." + (", было сжатие" if size.get("compacted") else "")
    ctx.log.info(f"сессия {key} ({sid[:14]}…): {why} — ротация с передачей дел")
    if ctx.dry_run:
        return sid
    final, _ = eng.run(
        prompts.text("session.handoff"),
        cwd=workspace(ctx),
        resume=sid,
        agent=READER,
        stream_path=os.path.join(tracedir(ctx), f"oc-handoff-{ctx.run_id}.jsonl"),
    )
    m = re.search(r"===\s*handoff\s*===\s*(.+?)(?:===\s*end\s*===|$)", final or "", re.S)
    note = (m.group(1) if m else (final or "")).strip()[:6000]
    u = _tk(key)
    if note:
        units.put(ctx.ledger, u, "handoff", {"text": note, "from": sid, "at": time.time()})
    k = ekey(eng, key)
    ctx.ledger.set_state(f"{k}#prev", sid)
    ctx.ledger.set_state(k, "")
    ctx.ledger.audit("session.rotate", key, "ok", f"{sid} ({why})", run_id=ctx.run_id)
    return ""


from orchestrator.services.vcs.repo import git_ok as _git_out  # noqa: E402 — вывод git, '' при ошибке


def facts_now(ctx, key: str) -> str:
    """Факты по MR задачи, посчитанные кодом сейчас — чтобы первый ход не добывал их вызовами.
    22.11 (ревью сессий ADAS-55324): передача дел утверждала «правки не закоммичены», а HEAD был запушен.
    29.11 (бэклог, ×12): было только id/ветка/head/sha клона — модель тянула mr_info, ci_jobs, mr_diff stat,
    git branch (ADAS-55267: ~37 тыс. токенов первого хода), не знала, что MR задачи уже влит и что клон на чужой
    ветке (ADAS-53850). Теперь: состояние MR (и влитые/закрытые), CI head, сколько файлов в диффе, ветка клона и где
    его HEAD относительно head MR."""
    from orchestrator.services.vcs.repo import daemon_path

    gl = getattr(ctx.services, "gitlab", None)
    if not re.fullmatch(r"[A-Z][A-Z0-9]+-\d+", _tk(key)) or not hasattr(gl, "mrs_for_ticket"):
        return ""
    try:
        try:
            mrs = gl.mrs_for_ticket(_tk(key), state="all")
        except TypeError:  # фейк без state
            mrs = gl.mrs_for_ticket(_tk(key))
    except Exception:  # noqa: BLE001 — факты необязательны
        return ""
    opened = [m for m in mrs if m.get("state", "opened") == "opened"]
    done = [m for m in mrs if m.get("state", "opened") != "opened"][:3]
    lines = []
    for m in (opened + done)[:8]:
        state = m.get("state") or "opened"
        head = str(m.get("sha") or "")[:9]
        tag = {"opened": "открыт", "merged": "влит", "closed": "закрыт без мержа"}.get(state, state)
        tag += ", черновик" if m.get("draft") else ""
        line = f"- {m['id']} [{tag}] ({m.get('branch', '')}): head в GitLab {head or '?'}"
        if state == "opened":
            line += _mr_ci(gl, m["id"]) + _mr_files(gl, m["id"]) + _clone_state(ctx, m, daemon_path)
        lines.append(line)
    return "\n".join(lines)


def _mr_ci(gl, mr_id: str) -> str:
    try:
        c = gl.ci(mr_id) if hasattr(gl, "ci") else {}
    except Exception:  # noqa: BLE001
        return ""
    st = (c or {}).get("status") or ""
    if not st:
        return ""
    failed = (c.get("failed") or [])[:3]
    return f"; CI {st}" + (f" (упало: {', '.join(failed)})" if failed else "")


def _mr_files(gl, mr_id: str) -> str:
    try:
        files = gl.changed_files(mr_id) if hasattr(gl, "changed_files") else None
    except Exception:  # noqa: BLE001
        return ""
    return f"; в диффе файлов {len(files)}" if files is not None else ""


def _clone_state(ctx, m: dict, daemon_path) -> str:
    """Клон демона: ветка, HEAD относительно head MR, незакоммиченное."""
    path = daemon_path(ctx.settings, m.get("project", "")) if m.get("project") else ""
    local = _git_out(path, "rev-parse", "HEAD") if path and os.path.isdir(path) else ""
    if not local:
        return ""
    branch = _git_out(path, "branch", "--show-current") or "detached"
    sha = str(m.get("sha") or "")
    if sha and local == sha:
        where = "на head MR"
    elif branch != m.get("branch"):
        where = f"на другой ветке {branch} — код MR: git show origin/{m.get('branch', '')}:<путь>"
    elif not sha or not _ancestor(path, sha, sha):  # head MR в клон ещё не подтянут — сравнить нечем
        where = "head MR в клоне нет (не подтянут)"
    elif _ancestor(path, local, sha):
        where = "отстаёт от head MR"
    elif _ancestor(path, sha, local):
        where = "впереди head MR (не запушено)"
    else:
        where = "разошёлся с head MR"
    dirty = _git_out(path, "status", "--porcelain")
    n_dirty = len([x for x in dirty.splitlines() if x.strip()])
    return f"; клон демона на {branch} @ {local[:9]} — {where}, " + (
        f"незакоммиченных файлов {n_dirty}" if n_dirty else "чисто"
    )


def _ancestor(path: str, a: str, b: str) -> bool:
    from orchestrator.services.vcs.repo import git as run_git

    try:
        return run_git(path, "merge-base", "--is-ancestor", a, b, timeout=10).returncode == 0
    except Exception:  # noqa: BLE001
        return False


def handoff_note(ctx, key: str) -> str:
    """Передача дел от прошлой сессии задачи — блоком в старт новой (ротация); '' если не было. К тексту модели —
    факты, посчитанные кодом сейчас (они важнее текста: текст писался до ротации и мог устареть)."""
    from orchestrator.services import units

    h = units.get(ctx.ledger, _tk(key), "handoff") or {}
    if not h.get("text"):
        return ""
    facts = facts_now(ctx, key)
    tail = f"\n\n## Факты сейчас (посчитаны оркестратором — важнее текста выше)\n{facts}" if facts else ""
    return prompts.block("# ПЕРЕДАЧА ДЕЛ ОТ ПРОШЛОЙ СЕССИИ ЭТОЙ ЗАДАЧИ\n" + h["text"] + tail)


def save_session(ctx, key: str, sid: str, tag: str, eng=None) -> None:
    """sid → ledger (резюм + ручное подключение) и человекочитаемый транскрипт в traces."""
    if not sid:
        return
    eng = _eng(ctx, eng)
    if getattr(ctx, "dry_run", False):  # dry: только транскрипт — sid (часто форк) в ledger не пишем (H6)
        eng.dump_session(sid, workspace(ctx), os.path.join(tracedir(ctx), f"oc-{tag}-{ctx.run_id}.md"))
        return
    ctx.ledger.set_state(ekey(eng, key), sid)
    _remember_size(ctx, sid, eng)
    label_session(ctx, key, sid, eng)
    eng.dump_session(sid, workspace(ctx), os.path.join(tracedir(ctx), f"oc-{tag}-{ctx.run_id}.md"))


def session_label(key: str) -> str:
    """Ключ сессии → метка в заголовке: ADAS-N; mr-adas-software-navigation-navigation-430 → navigation!430; треды — чат."""
    k = _tk(key)
    if re.fullmatch(r"[A-Z][A-Z0-9]+-\d+", k):
        return k
    m = re.match(r"mr-(.+)-(\d+)$", k)
    if m:
        return f"{m.group(1).split('-')[-1]}!{m.group(2)}"
    if k.startswith(("thread-", "glthread-", "dm-")):
        return "чат"
    return ""


def label_session(ctx, key: str, sid: str, eng=None) -> None:
    """Префикс заголовка сессии по задаче/MR — один раз на сессию (заголовок появляется после первого хода)."""
    eng = _eng(ctx, eng)
    label = session_label(key)
    if not label or getattr(ctx, "dry_run", False) or not hasattr(eng, "label_session"):
        return
    mark = f"session.labeled.{sid}"
    if ctx.ledger.get_state(mark, ""):
        return
    if eng.label_session(sid, label):
        ctx.ledger.set_state(mark, label)


def _peak(size: dict) -> int:
    """Контекст сессии для порога ротации: пик по шагам и ходам, а не последний шаг (бэклог 29.11)."""
    return max(int(size.get("ctx") or 0), int(size.get("peak") or 0))


def _remember_size(ctx, sid: str, eng) -> None:
    """Контекст последнего хода сессии (поток opencode) → session.ctx.<sid>; было сжатие — отметки «правила/рунбуки уже
    отправлены» в эту сессию сбрасываются: после сжатия «правила — выше» указывали в пустоту (аудит 21.11: 38 из 173)."""
    from orchestrator.services.engines import opencode as oc_mod

    u = getattr(oc_mod, "USAGE", {}).get(sid)
    if not u or getattr(eng, "name", "opencode") != "opencode":
        return
    prev = _size(ctx, sid)
    cur = {
        "ctx": u["ctx"] or prev.get("ctx", 0),
        "peak": max(int(u.get("peak") or 0), int(prev.get("peak") or 0), int(u["ctx"] or 0)),
        "compacted": bool(u.get("compacted") or prev.get("compacted")),
    }
    ctx.ledger.set_state(f"session.ctx.{sid}", json.dumps(cur))
    if u.get("compacted"):
        ctx.ledger.set_state(f"prompt.sent.{sid}", "")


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
    from orchestrator.services.vcs.repo import daemon_path

    path0 = daemon_path(ctx.settings, mr.get("project", "")) if mr.get("project") else ""
    if path0 and run_git(path0, "merge-base", "--is-ancestor", sha, seen).returncode == 0:
        # 23.11 (ревью сессий ADAS-55267): задание из очереди несло head на момент постановки, сессия уже знает
        # свой более новый пуш — «коммиты не от тебя (e3802f49..de4e61d2)» с перевёрнутым диапазоном
        return ""
    # 22.11 (ревью сессий ADAS-52774): только диапазон sha — модель искала коммиты сама (shell отбит, git_read);
    # список коммитов и файлов — сразу, если клон демона их знает
    path = path0
    log = _git_out(path, "log", "--oneline", "--stat", "--format=%h %an: %s", f"{seen}..{sha}") if path else ""
    note = prompts.render("session.delta", branch=mr.get("branch", ""), mr=mr["id"], seen=seen[:8], sha=sha[:8])
    if log:
        note += "\nКоммиты:\n" + (log if len(log) <= 1500 else log[:1500] + "\n…")
    return prompts.block(note)


def task_brief(ctx, ticket: str, mr: dict | None = None) -> str:
    """Самодостаточный промпт восстановления контекста (холодный старт): факты и указатели
    детерминированно, код/дифф агент дособирает сам."""
    gl = ctx.services.gitlab
    if mr is not None and mr.get("mine") is False:  # чужой MR (fix_pipeline --mr)
        head = prompts.render("session.brief_foreign", mr=mr["id"])
    else:
        who = f"задачи {ticket}" if ticket else f"MR {(mr or {}).get('id', '')}"
        head = prompts.render("session.brief_mine", who=who)
    task = "(нет тикета)"
    if ticket:
        row = {}
        try:
            rows = ctx.services.jira.search(f"key = {ticket}") if ctx.services.jira else []
            row = rows[0] if rows else {}
        except Exception as e:  # noqa: BLE001 — нет Jira: агент сам сходит jira_search
            ctx.log.info(f"brief {ticket}: jira недоступна ({type(e).__name__})")
        body = f"{ticket}: {row.get('summary', '')}\n{row.get('description', '')}".strip()
        task = body if row else f"{ticket} (текст возьми через jira_search)"
    mrs = []
    try:
        mrs = list(gl.mrs_for_ticket(ticket)) if ticket else []
    except Exception:  # noqa: BLE001
        mrs = []
    if mr and mr["id"] not in {m.get("id") for m in mrs}:
        mrs.insert(0, mr)
    done = [t for t in (mr or {}).get("threads", []) if t.get("resolved")]
    return prompts.render(
        "session.brief",
        head=head,
        task=task,
        mrs="\n".join(
            f"- {m['id']} · ветка {m.get('branch', '')} · каталог "
            f"{repo_dir_for(ctx, m.get('project', ''))}/ · {m.get('web_url', '')}"
            for m in mrs
        )
        or "(нет)",
        description=(mr or {}).get("description", "")[:3000] or "(нет)",
        resolved="\n".join(f"- {t.get('path', '')}:{t.get('line', 0)} «{t.get('text', '')[:200]}»" for t in done[:20])
        or "(нет)",
        ws=workspace(ctx),
    )


def open_task_session(
    ctx,
    key: str,
    ticket: str,
    mr: dict | None,
    tag: str,
    *,
    sid: str | None = None,
    timeout: int | None = None,
    eng=None,
) -> tuple[str, str]:
    """Сессия задачи для хода юзкейса → (sid, префикс промпта).
    Тёплая: sid + дельта «что изменилось с прошлого хода». Холодная: отдельный ход восстановления
    контекста (orc-reader) → чекпоинт === context === в ledger. Не вышло — sid '' и бриф префиксом.
    sid — уже вычисленный task_session (не звать второй раз: --fresh срабатывает однократно).
    """
    eng = _eng(ctx, eng)
    sid = task_session(ctx, key, eng) if sid is None else sid
    if sid:
        note = delta_note(ctx, key, mr) if mr else ""
        if mr:
            mark_seen(ctx, key, mr["id"], mr.get("sha", ""))
        return sid, note
    brief = handoff_note(ctx, key) + task_brief(ctx, ticket, mr)
    final, sid = eng.run(
        brief,
        cwd=workspace(ctx),
        agent=READER,
        timeout=timeout,
        stream_path=os.path.join(tracedir(ctx), f"oc-context-{ctx.run_id}.jsonl"),
    )
    if not sid:
        return "", brief + "\n\n"
    save_session(ctx, key, sid, "context", eng)
    ctx.ledger.audit("session.bootstrap", key, "ok", sid, run_id=ctx.run_id)
    m = re.search(r"===\s*context\s*===\s*(.+)", final or "", re.S)
    if m:
        from orchestrator.services import units

        u = _tk(key)
        units.put(
            ctx.ledger, f"mr:{mr['id']}" if u.startswith("mr-") and mr else u, "context", m.group(1).strip()[:4000]
        )
    if mr:
        mark_seen(ctx, key, mr["id"], mr.get("sha", ""))
    return sid, ""


def ride_conflict_turn(ctx, key: str, path: str, files: list[str], branch: str, tag: str) -> None:
    """Конфликт в ветке наката (чужие правки дня) — ход кодера в сессии задачи в чекауте ветки (MR не трогается).
    Общее у ride_bot (накат adcu) и aw_ride (накат AW)."""
    eng = engine(ctx, "task")
    rd = repo_dir(ctx, path)
    prompt = prompts.render(
        "task.ride_conflict", branch=branch, key=key, files="\n".join(f"- {rd}/{f}" for f in files), repo_dir=rd
    )
    coder_turn(ctx, prompt, key=key, sid=task_session(ctx, key, eng), repo_path=path, tag=tag, eng=eng)


def work_pending(ctx, mr: dict) -> str:
    """По MR идёт или ждёт работа (цепочка сессии задачи занята; в очереди work — элемент её тикета или этого MR)
    → что именно; '' — свободен. Ревью и тяжёлые сборки на head, который вот-вот сменится, — впустую (ревью 26.11:
    adcu!2949 — ревью за 5 мин до пуша задачи и лишний ход ответов «уже сделано»; ~7 сборок TDA4 за неделю)."""
    from orchestrator.core.slots import session_busy

    skey = session_key(mr)
    if session_busy(skey, lockdir(ctx)):
        return f"сессия {_tk(skey)} занята"
    ticket = parent_ticket(mr)
    for st in ("running", "queued"):
        for w in ctx.ledger.work_items(st, limit=200):
            k = str(w.get("key") or "")
            if (ticket and k.startswith(ticket)) or mr.get("id", "?") in k or mr.get("id", "?") in str(w.get("payload") or ""):
                return f"в очереди: {w.get('kind')} {k[:60]} ({st})"
    return ""


def _has_changes(path: str) -> bool:
    r = run_git(path, "status", "--porcelain")
    return bool(r.stdout.strip())


_ORC_ROOT = os.path.realpath(paths.ROOT)


def protected_snapshot(ctx) -> dict:
    """git status ручных чекаутов и самого оркестратора в workspace (не клонов демона .orc/*): кодер orc-dev
    ходит с cwd=workspace и правом edit — правка вне своего клона не откатывается и не видна (ревью кода, S1)."""
    ws, out = workspace(ctx), {}
    try:
        names = sorted(os.listdir(ws))
    except OSError:
        return out
    for d in names:
        path = os.path.join(ws, d)
        if d.startswith(".") or not os.path.isdir(os.path.join(path, ".git")):
            continue
        r = run_git(path, "status", "--porcelain", "--ignore-submodules=all", timeout=60)
        if os.path.realpath(path) == _ORC_ROOT:
            # сам оркестратор правят и люди (разработка идёт параллельно с ходами демона) — ложное срабатывание
            # сорвало слияние adcu!2841 после 40 мин хода. Сторожим то, что демон потом ИСПОЛНЯЕТ: verify/lock
            # скрипты и deploy
            out[path] = "\n".join(
                ln for ln in r.stdout.splitlines() if ln[3:].startswith(("config/verify/", "config/lock/", "deploy/"))
            )
        else:
            out[path] = r.stdout
    return out


def protected_check(ctx, before: dict, what: str, allow: str = "") -> None:
    """Сравнить со снимком до хода кодера: тронул чужое — ❗ и SkipItem (не пушим, не отвечаем «поправил»)."""
    from orchestrator.core.errors import SkipItem

    after = protected_snapshot(ctx)
    own = os.path.realpath(allow) if allow else ""
    changed = [p for p in before if after.get(p) != before[p] and os.path.realpath(p) != own]
    if changed:
        names = ", ".join(os.path.basename(p) for p in changed)
        ctx.report(
            what,
            f"❗ к тебе: кодер изменил файлы вне своего клона ({names}) — не пушу; проверь "
            f"git status (если правил ты сам в это время — игнорируй)",
            once=f"s1:{what}:{names}",
        )
        raise SkipItem(f"{what}: кодер тронул {names} — вне своего клона")


_REFUSAL = re.compile(
    r'"skipped"\s*:\s*\[\s*\{|не (могу|удаётся|удается|получится)|нельзя|нет доступа|невозможно', re.I | re.M
)


def _refusal(final: str) -> bool:
    """Ответ — обоснованный отказ (skipped с причиной, «нельзя/нет доступа»; `cause:` — нет, его пишет и починка): толкать «правь сейчас» бесполезно —
    аудит сессий 21.11: из 18 толчков правка появилась в 3, в остальных модель повторила тот же отказ."""
    return bool(_REFUSAL.search(final or ""))


def coder_turn(ctx, prompt: str, *, key: str, sid: str, repo_path: str, tag: str, eng=None):
    """Ход правки в сессии задачи (orc-dev, cwd=workspace) → (final, sid).
    Резюм на qwen бывает уходит в разведку без правок → один повтор с жёстким «правь сейчас»."""
    oc, ws, td = _eng(ctx, eng), workspace(ctx), tracedir(ctx)
    guard = protected_snapshot(ctx)
    # dry — ход в форке: правка откатывается, а живая сессия не должна «помнить», что поправила (ревью кода, H6)
    final, new = oc.run(
        prompt,
        cwd=ws,
        resume=sid,
        agent=DEV,
        stream_path=os.path.join(td, f"oc-{tag}-{ctx.run_id}.jsonl"),
        **({"fork": True} if ctx.dry_run and sid else {}),
    )
    sid = new or sid
    head = run_git(repo_path, "rev-parse", "HEAD").stdout.strip()
    nudged = f"nudge.{key}.{head[:12]}"
    if sid and not _has_changes(repo_path) and _refusal(final):
        ctx.log.info(f"{tag}: ход без правок с обоснованным отказом — без толчка")
    elif sid and not _has_changes(repo_path) and ctx.ledger.get_state(nudged, ""):
        ctx.log.info(f"{tag}: ход без правок, толчок на этом head уже был — без второго")
    elif sid and not _has_changes(repo_path):
        ctx.log.info(f"{tag}: ход без правок — повтор с «правь сейчас»")
        if not ctx.dry_run:
            ctx.ledger.set_state(nudged, "1")
        again, new = oc.run(
            prompts.render("session.coder_nudge", repo_dir=repo_dir(ctx, repo_path)),
            cwd=ws,
            resume=sid,
            agent=DEV,
            stream_path=os.path.join(td, f"oc-{tag}-retry-{ctx.run_id}.jsonl"),
        )
        final, sid = again or final, new or sid
    save_session(ctx, key, sid, tag, oc)
    protected_check(ctx, guard, f"{tag} {key}", allow=repo_path)
    return final, sid
