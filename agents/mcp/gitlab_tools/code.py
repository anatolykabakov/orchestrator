"""Код и MR в GitLab: дифф MR, файл/поиск/дерево любой репы в точном ref, проекты группы, MR (мои, по тикету,
мета, обсуждения), создание MR."""

from __future__ import annotations

from orchestrator.services.units import when as _when
from orchestrator.agents.mcp.gitlab_tools import common as C
from orchestrator.agents.mcp.gitlab_tools.common import _NUM, _STR


_NOISE = __import__("re").compile(
    r"(^|/)(tests?|testing|docs?|doc)/|\.lock$|(^|/)conan\.lock$|package-lock\.json$|\.md$|_test\.|/test_"
)


MR_DIFF_CAP = 12000  # 22.11: 30 тыс. — крупнейший вброс в контекст (ревью сессий lmb!151); как git_read


MR_DIFF_SOFT = 6000  # больше без path — список файлов + влезающие целиком


GREP_CHARS = 6000  # ответ gitlab_grep — по знакам, не по числу совпадений (26.11: 8 и 16 тыс. на вызов)


def _cap_lines(lines: list[str], budget: int = GREP_CHARS) -> str:
    out, used = [], 0
    for i, ln in enumerate(lines):
        if out and used + len(ln) > budget:
            return "\n".join(out) + f"\n… ещё {len(lines) - i} совпадений не показано — сузь query, path или ref"
        out.append(ln)
        used += len(ln) + 1
    return "\n".join(out)


def _mr_diff(a):
    """Дифф MR: stat=1 — список файлов с числом строк; path — только файлы, где путь содержит подстроку; по
    умолчанию без tests/docs/lock (они перечислены внизу, all=1 — целиком). Аудит сессий 21.11: дифф на 41 тыс. —
    тесты 14, доки 13, lock 2; 52% вызовов mr_diff повторяли уже полученное целиком."""
    gl = C._gl()
    ch = gl.changes(a["mr"]) if hasattr(gl, "changes") else None
    if ch is None:
        return gl.diff(a["mr"]) or "(дифф пуст)"

    def size(c):
        lines = (c.get("diff") or "").splitlines()
        return sum(1 for x in lines if x.startswith("+")), sum(1 for x in lines if x.startswith("-"))

    if str(a.get("stat") or "").lower() in ("1", "true", "да"):
        rows = [f"{c['new_path']}  +{size(c)[0]} -{size(c)[1]}" for c in ch]
        return "\n".join(rows) or "(дифф пуст)"
    want = str(a.get("path") or "").strip()
    full = str(a.get("all") or "").lower() in ("1", "true", "да")
    shown, skipped = [], []
    for c in ch:
        p = c.get("new_path") or c.get("old_path") or ""
        if want and want not in p:
            continue
        if not want and not full and _NOISE.search(p):
            skipped.append(f"{p} (+{size(c)[0]} -{size(c)[1]})")
            continue
        shown.append(f"--- {c['old_path']}\n+++ {c['new_path']}\n{c.get('diff', '')}")
    out = "\n".join(shown) or "(нет файлов под фильтр)"
    if not want and len(out) > MR_DIFF_SOFT:
        # 26.11 (ревью сессий 25.11, 55323): дифф двух MR без path — 14,7 тыс., потом те же файлы по одному ещё
        # 15 тыс. Большой дифф: список всех файлов + целиком те, что влезают; остальное — path=<файл>
        rows, fit, used = [], [], 0
        for s in shown:
            head = s.split("\n", 2)[1][4:]
            rows.append(f"{head}  ({len(s)} зн.)")
            if used + len(s) <= MR_DIFF_SOFT:
                fit.append(s)
                used += len(s)
        out = (
            f"дифф {len(out)} знаков — файлы ({len(shown)}):\n" + "\n".join(rows)
            + ("\n\nцеликом (влезли):\n" + "\n".join(fit) if fit else "")
            + "\n\nостальные — mr_diff path=<файл> (подстрока пути)"
        )
    if len(out) > MR_DIFF_CAP:
        out = out[:MR_DIFF_CAP] + f"\n… обрезано ({len(out)} знаков): сузь path=<файл> или stat=1"
    if skipped:
        out += "\n\n[не показаны (tests/docs/lock) — path=<файл> или all=1: " + "; ".join(skipped[:30]) + "]"
    return out


def _gitlab_file(a):
    kw = {"max_chars": int(a["max_chars"])} if str(a.get("max_chars") or "").isdigit() else {}
    return C._gl().file(
        a["project"], a["path"], a.get("ref") or "HEAD", int(a.get("start") or 1), int(a.get("end") or 0), **kw
    )


GROUP_GREP_S = 120  # поиск по группе — не дольше, дальше частичный ответ с подсказкой сузить


def _files_only(keys: list[str]) -> str:
    """«файл: N» вместо строк с текстом — ответ на «есть ли / кто использует» (28.11, ревью сессий: 10 тыс. знаков
    тел строк ради вывода «потребителя нет»)."""
    import collections

    n = collections.Counter(keys)
    return _cap_lines([f"{k}: {c}" for k, c in sorted(n.items())]) or "нет совпадений"


def _gitlab_grep(a):
    files = str(a.get("files") or "").lower() in ("1", "true", "yes", "да")
    if a.get("group") and not a.get("project"):
        st: dict = {}
        hits = C._gl().group_grep(a["group"], a["query"], int(a.get("limit") or 300), budget_s=GROUP_GREP_S, stats=st)
        if files:
            text = _files_only([f"{pr} {p}" for pr, p, _ln, _t in hits])
        else:
            text = _cap_lines([f"{pr} {p}:{ln}: {t[:300]}" for pr, p, ln, t in hits]) or "нет совпадений"
        if st.get("scanned", 0) < st.get("total", 0):
            text += (
                f"\n(просмотрено {st['scanned']} из {st['total']} реп за {st['seconds']} с — дальше не ищу: сузь группу "
                "(adas/mw/adcu/sw, adas/software/…) или найди репу через gitlab_projects / aw_publishers и ищи по project)"
            )
        return text
    hits = C._gl().grep(a["project"], a["query"], a.get("ref"), int(a.get("limit") or 100))
    if files:
        return _files_only([p for p, _ln, _t in hits])
    return _cap_lines([f"{p}:{ln}: {t[:400]}" for p, ln, t in hits]) or "нет совпадений"


def _gitlab_projects(a):
    """22.11 (ревью сессий): список группы без фильтра — до 18 тыс. знаков; filter — подстрока пути, ≤ 100 строк."""
    flt = str(a.get("filter") or "").lower()
    names = C._gl().group_projects(a["group"], search=flt)
    if not names:
        return f"в {a['group']} нет проектов с «{flt}»" if flt else "проектов нет (или нет доступа к группе)"
    hit = [n for n in names if flt in n.lower()] if flt else names
    out = hit[:100]
    more = f"\n… ещё {len(hit) - 100} — уточни filter" if len(hit) > 100 else ""
    return ("\n".join(out) + more) if hit else f"в {a['group']} нет проектов с «{flt}»"


def _gitlab_tree(a):
    files = C._gl().tree(a["project"], a.get("path", ""), a.get("ref", "HEAD"))
    return "\n".join(files) or "пусто"


def _gitlab_mrs(a):
    which = a.get("which", "mine")
    mrs = C._gl().review_queue() if which == "review" else C._gl().open_mrs()
    # кликабельные markdown-ссылки (Mattermost их рендерит): [ref](web_url)
    return "\n".join(f"[{m['id']}]({m.get('web_url', '')}) {m.get('title', '')}" for m in mrs) or "нет MR"


def _mrs_for_ticket(a):
    mrs = C._gl().mrs_for_ticket(a["ticket"])
    return (
        "\n".join(f"[{m['id']}]({m.get('web_url', '')}) ({m.get('project')}) {m.get('title', '')}" for m in mrs)
        or "нет MR"
    )


def _mr_info(a):
    m = C._gl().get_mr(a["mr"]) or {}
    if not m:
        return "MR не найден"
    return (
        f"{m['id']} · {m.get('title', '')}\n"
        f"автор {m.get('author', '')} · {m.get('branch', '')} → {m.get('target', '')} · "
        f"{'Draft' if m.get('draft') else 'Ready'} · head {m.get('sha', '')[:8]} · {m.get('web_url', '')}\n\n"
        f"ОПИСАНИЕ:\n{m.get('description') or '(пусто)'}"
    )


def _mr_discussions(a):
    """Треды MR с ответами: кто, когда, что; открыт/решён; где (файл:строка)."""
    notes = C._gl().mr_notes(a["mr"])
    # 23.11 (ревью сессий): без фильтра — 22 тыс. знаков, следом повтор с open_only; по умолчанию — открытые
    if str(a.get("open_only", "true")).lower() not in ("0", "false", "no"):
        notes = [n for n in notes if not n["resolved"]]
    by_thread: dict = {}
    for n in notes:
        by_thread.setdefault(n["thread"], []).append(n)
    out = []
    for tid, ns in by_thread.items():
        head = ns[0]
        where = f" {head['path']}:{head['line']}" if head["path"] else ""
        state = "решён" if head["resolved"] else "открыт"
        out.append(f"### тред {tid[:8]}{where} — {state}")
        for n in ns:
            who = "агент" if n["agent"] else n["author"]
            body = n["text"].replace("<!-- orc:fix-comments -->", "").strip()
            out.append(f"- {_when(n['at'])} {who}: {body[:8000]}")
    return "\n".join(out) or "обсуждений нет"


def _create_mr(a):
    return str(C._gl().create_mr(a["project"], a["source"], a["target"], a.get("title", ""), a.get("description", "")))


TOOLS = {
    "mr_diff": (
        {"mr": _STR, "path": _STR, "stat": _STR, "all": _STR},
        ["mr"],
        "Дифф MR — что ИМЕННО изменил этот MR (вкл. бампы пинов). stat=1 — сначала список файлов (+/− строк); "
        "path=<подстрока пути> — только эти файлы; по умолчанию без tests/docs/lock (перечислены внизу), all=1 — всё. "
        "Без path и больше ~6 тыс. знаков — список файлов и целиком те, что влезли; остальные — path=.",
        _mr_diff,
    ),
    "gitlab_file": (
        {"project": _STR, "path": _STR, "ref": _STR, "start": _NUM, "end": _NUM, "max_chars": _NUM},
        ["project", "path"],
        "Прочитать файл любой репы в ТОЧНОЙ версии (ref), с номерами строк. Окно ~11 тыс. знаков: в первой строке "
        "ответа — какие строки показаны и start для продолжения; нужен участок — start/end (найди строку gitlab_grep). "
        "Показанное не запрашивай снова.",
        _gitlab_file,
    ),
    "gitlab_grep": (
        {"project": _STR, "group": _STR, "query": _STR, "ref": _STR, "limit": _STR, "files": _STR},
        ["query"],
        "Поиск по коду (по ключевым словам, не regex), до limit совпадений: project — одна репа на ref; "
        "group вместо project — все репы группы с подгруппами (дефолтные ветки), напр. "
        "adas/software/feature_implementation — функции. По группе — не дольше 2 мин (сотни реп): узкая подгруппа "
        "или сначала найди репу (gitlab_projects, aw_publishers) и ищи по project. Ответ — до ~6 тыс. знаков "
        "(файл:строка: текст), дальше «ещё N» — сузь query. files=true — только «файл: число совпадений», без "
        "текста строк: для вопросов «есть ли / кто использует» (один запрос с точным символом, не перебор).",
        _gitlab_grep,
    ),
    "gitlab_projects": (
        {"group": _STR, "filter": _STR},
        ["group"],
        "Репы группы GitLab с подгруппами (напр. adas/software, adas/software/feature_implementation): полные пути "
        "проектов; filter — подстрока пути (navigation → adas/software/navigation/navigation). Не больше 100 строк.",
        _gitlab_projects,
    ),
    "gitlab_tree": (
        {"project": _STR, "path": _STR, "ref": _STR},
        ["project"],
        "Список файлов репы на ref (рекурсивно, опц. под каталогом path).",
        _gitlab_tree,
    ),
    "gitlab_mrs": ({"which": _STR}, [], "Мои открытые MR (which=mine|review).", _gitlab_mrs),
    "mrs_for_ticket": (
        {"ticket": _STR},
        ["ticket"],
        "MR задачи ADAS-NNNNN по всем репам.",
        _mrs_for_ticket,
    ),
    "mr_info": (
        {"mr": _STR},
        ["mr"],
        "MR целиком: заголовок, описание, ветки, Draft/Ready, автор, head.",
        _mr_info,
    ),
    "mr_discussions": (
        {"mr": _STR, "open_only": _STR},
        ["mr"],
        "Треды обсуждения MR с ответами (кто/когда/что, файл:строка, открыт/решён). По умолчанию только "
        "открытые; open_only=false — все, включая решённые.",
        _mr_discussions,
    ),
    "create_mr": (
        {"project": _STR, "source": _STR, "target": _STR, "title": _STR, "description": _STR},
        ["project", "source", "target"],
        "Создать MR из запушенной ветки.",
        _create_mr,
    ),
}
