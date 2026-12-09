"""Confluence: страница текстом, вложения, скачивание; флеймграф SVG — топ и сравнение (02.12 ADAS-55753)."""

from __future__ import annotations

from orchestrator.core.mcp.gitlab_tools import common as C
from orchestrator.core.mcp.gitlab_tools.common import _NUM, _STR

PAGE_CAP = 30_000


def _cf():
    return C._confluence()


def _page(a):
    p = _cf().page(a["page"])
    full = str(a.get("full", "")).lower() in ("1", "true", "yes")
    text = p["text"]
    if not full and len(text) > PAGE_CAP:
        text = text[:PAGE_CAP] + f"… [обрезано: {PAGE_CAP} из {len(p['text'])} знаков, целиком — full: true]"
    return f"{p['title']} (id {p['id']}, {p['space']}, версия {p['version']} от {p['updated'][:10]})\n\n{text}"


def _attachments(a):
    import re

    pid, rows = _cf().attachments(a["page"])
    rx = re.compile(a["grep"], re.I) if a.get("grep") else None
    rows = [r for r in rows if not rx or rx.search(r["name"])]
    if not rows:
        return f"страница {pid}: вложений нет" + (f" по /{a['grep']}/" if rx else "")
    lines = [f"страница {pid}: вложений {len(rows)} (имя · размер · дата) — скачать: confluence_download"]
    lines += [f"- {r['name']} · {r['size'] / 1e6:.1f} МБ · {r['when']}" for r in rows]
    return "\n".join(lines)


def _download(a):
    path = _cf().download(a["page"], a["name"])
    hint = " — флеймграф: flamegraph_top / flamegraph_top(compare)" if path.endswith(".svg") else ""
    return f"скачано: {path}{hint}"


def _flamegraph(a):
    from orchestrator.core.services import flamegraph

    limit = int(a.get("limit") or 40)
    mode = str(a.get("mode") or "")
    if mode not in ("", "roots"):
        return "ERROR: flamegraph_top: mode — пусто (имена) или roots (потоки)"
    if a.get("compare"):
        return flamegraph.compare(a["file"], a["compare"], a.get("grep", ""), limit, mode)
    return flamegraph.top(a["file"], a.get("grep", ""), limit, mode)


TOOLS = {
    "confluence_page": (
        {"page": _STR, "full": _STR},
        ["page"],
        "Страница Confluence текстом (таблицы — строками | a | b |, вложения в тексте — [вложение: имя]). page — "
        "ссылка (/display/SPACE/Title, ?pageId=N) или id; до 30 тыс. знаков, full: true — целиком.",
        _page,
    ),
    "confluence_attachments": (
        {"page": _STR, "grep": _STR},
        ["page"],
        "Вложения страницы Confluence: имя, размер, дата; grep — регэксп по имени (fg_.*11_2026).",
        _attachments,
    ),
    "confluence_download": (
        {"page": _STR, "name": _STR},
        ["page", "name"],
        "Скачать вложение страницы Confluence в var/confluence/<id>/ (до 200 МБ; уже скачанное не качается) → путь.",
        _download,
    ),
    "flamegraph_top": (
        {"file": _STR, "grep": _STR, "limit": _NUM, "compare": _STR, "mode": _STR},
        ["file"],
        "Флеймграф SVG (FlameGraph) в % от корня. По умолчанию — имена: incl (с вызванным, без двойного счёта "
        "вложенных повторов имени) и self (собственное время; self по фильтру складывается точно). mode: roots — "
        "потоки (первый уровень над корнем, aw_pool_<N> → aw_pool_<*>; доли потоков складываются точно). grep — "
        "регэксп по имени (aw_pool|pthread_cond); compare — путь второго SVG: разница долей A→B (замеры разной длины).",
        _flamegraph,
    ),
}
