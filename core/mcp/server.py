"""stdio JSON-RPC сервер MCP над словарём инструментов {имя: (props, required, описание, обработчик)}: протокол, проверка
аргументов, кэш повторов, пул потоков. Общий у orcgitlab (mcp/gitlab) и orcbags (mcp/bags) — раньше bags импортировал
весь gitlab-сервер ради serve."""

from __future__ import annotations

import json
import re
import sys


def tool_list(tools: dict) -> list[dict]:
    return [
        {"name": n, "description": d, "inputSchema": {"type": "object", "properties": props, "required": req}}
        for n, (props, req, d, _h) in tools.items()
    ]


_OUT = __import__("threading").Lock()


def _send(msg):
    with _OUT:  # ответы из потоков пула — строка JSON целиком
        sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
        sys.stdout.flush()


# Только чтение — повтор того же вызова в течение CACHE_TTL_S отдаётся из памяти с пометкой (22.11 ревью сессий:
# mr_discussions/jira_issue звались дважды подряд). 26.11: с постоянным `opencode serve` процесс MCP живёт часами
# на все ходы — кэш без срока отдавал через час старый тикет и рос без предела; теперь срок и предел записей.
CACHEABLE = {
    "mr_info",
    "mr_diff",
    "mr_discussions",
    "jira_issue",
    "jira_search",
    "gitlab_file",
    "gitlab_tree",
    "gitlab_grep",
    "gitlab_projects",
    "aw_publishers",
    "bag_read",
    "bag_grep",
    "bag_stats",
    "bag_agg",
}


def _bad_args(name: str, spec, args: dict) -> str:
    """Неизвестное имя аргумента или нет обязательного → ошибка со списком полей; иначе пусто.

    26.11 (проверка ревью сессий 25.11): jira_issue({ticket}) вместо {key}, build_contents({commit}) вместо {ref} —
    обработчик падал KeyError или молча игнорировал поле, модель искала сигнатуру search()-ем по 2–3 шага."""
    props, required = spec[0], spec[1]
    unknown = [k for k in args if k not in props]
    missing = [k for k in required if args.get(k) in (None, "")]
    if not (unknown or missing):
        return ""
    fields = ", ".join(f"{k}{'*' if k in required else ''}" for k in props)
    why = "; ".join(
        ([f"нет такого параметра: {', '.join(unknown)}"] if unknown else [])
        + ([f"не задан обязательный: {', '.join(missing)}"] if missing else [])
    )
    return f"ERROR: {name}: {why}. Параметры: {fields} (* — обязательный)"


CACHE_TTL_S = 600


CACHE_MAX = 64


def _call(tools: dict, cache: dict, lock, mid, name: str, args: dict, keylocks: dict) -> None:
    import contextlib
    import threading

    key = (name, json.dumps(args, sort_keys=True, ensure_ascii=False)) if name in CACHEABLE else None
    if key:
        with lock:
            kl, users = keylocks.get(key) or (threading.Lock(), 0)
            keylocks[key] = (kl, users + 1)
    try:
        with kl if key else contextlib.nullcontext():  # тот же вызов одновременно — второй ждёт и берёт из кэша
            _call_one(tools, cache, lock, mid, name, args, key)
    finally:
        if key:  # 27.11 (ревью): MCP живёт днями — лок ключа убирается, когда его больше никто не ждёт
            with lock:
                kl, users = keylocks[key]
                if users <= 1:
                    del keylocks[key]
                else:
                    keylocks[key] = (kl, users - 1)


def _call_one(tools: dict, cache: dict, lock, mid, name: str, args: dict, key) -> None:
    import time

    bad = _bad_args(name, tools[name], args) if name in tools else f"ERROR: нет инструмента {name}"
    with lock:
        hit = cache.get(key) if key else None
        if hit and time.time() - hit[0] > CACHE_TTL_S:
            cache.pop(key, None)
            hit = None
    if bad:
        text = bad
    elif hit:
        text = "(повтор: этот вызов с теми же аргументами уже был недавно — ответ тот же)\n" + hit[1]
    else:
        try:
            text = tools[name][3](args)
            if key and not str(text).startswith("ERROR"):
                with lock:
                    cache[key] = (time.time(), str(text))
                    while len(cache) > CACHE_MAX:
                        cache.pop(next(iter(cache)))
        except Exception as e:  # noqa: BLE001 — ошибка тулзы = текст агенту, не краш
            # PAT в URL (https://oauth2:<PAT>@…) из текста исключения — модели не отдаём (ревью 28.11)
            text = re.sub(r"oauth2:[^@\s]+@", "oauth2:***@", f"ERROR: {type(e).__name__}: {e}")
    _send(
        {
            "jsonrpc": "2.0",
            "id": mid,
            "result": {"content": [{"type": "text", "text": str(text)[:400_000]}], "isError": False},
        }
    )


def serve(tools: dict, server_name: str):
    """stdio JSON-RPC цикл MCP над словарём {имя: (props, required, описание, обработчик)}. Вызовы инструментов —
    в пуле потоков, ответы по id: 26.11 (ревью) один процесс MCP на все ходы постоянного `opencode serve`, и долгий
    build_check (минуты) блокировал MCP-вызовы второго слота модели и чата."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    cache: dict = {}
    keylocks: dict = {}
    lock = threading.Lock()
    pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="mcp")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        mid, method, params = req.get("id"), req.get("method"), req.get("params") or {}
        if method == "initialize":
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": mid,
                    "result": {
                        "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": server_name, "version": "0.1"},
                    },
                }
            )
        elif method == "notifications/initialized":
            pass
        elif method == "tools/list":
            _send({"jsonrpc": "2.0", "id": mid, "result": {"tools": tool_list(tools)}})
        elif method == "tools/call":
            pool.submit(_call, tools, cache, lock, mid, params.get("name"), params.get("arguments") or {}, keylocks)
        elif mid is not None:
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": mid,
                    "error": {"code": -32601, "message": "method not found"},
                }
            )
    pool.shutdown(wait=True)  # stdin закрыт — дождаться начатых вызовов
