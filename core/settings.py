"""Слоёный конфиг (план §10) + мини-YAML-парсер (zero-dep).

Слои (низко→высоко): code default < settings.yaml < settings.local.yaml < env < overrides.
Доступ по dotted-пути: ctx.settings.get("review.max_mrs_per_run", 3).

Поддерживаемый YAML-поднабор: вложенные мапы (отступ 2 пробела), списки скаляров
(`- item`), скаляры (bool/int/float/null/str), комментарии `#`. Этого хватает на
settings.yaml и jobs.yaml; списки-из-мап не поддерживаются намеренно.
"""

from __future__ import annotations

import re

import os
from typing import Any


def _scalar(token: str) -> Any:
    t = token.strip()
    if (t.startswith('"') and t.endswith('"')) or (t.startswith("'") and t.endswith("'")):
        return t[1:-1]
    low = t.lower()
    if low in ("true", "yes"):
        return True
    if low in ("false", "no"):
        return False
    if low in ("null", "~", ""):
        return None
    try:
        return int(t)
    except ValueError:
        pass
    try:
        return float(t)
    except ValueError:
        pass
    return t


def _strip_comment(line: str) -> str:
    """Срезать комментарий: первый '#' вне кавычек ('"…"' / "'…'"). '#' внутри кавычек — часть значения.
    Раньше при любой кавычке в строке комментарий не резался вовсе: `status: "Готово"  # …` давал статус
    с хвостом комментария (jira_close: no transition matching '"Готово"  # имя статуса…')."""
    quote = ""
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
            return line[:i]
    return line


def parse_yaml(text: str) -> dict:
    """Разбор YAML-поднабора: вложенные мапы, списки скаляров, скаляры, комментарии."""
    root: dict = {}
    stack: list[tuple[int, Any]] = [(-2, root)]

    for raw in text.splitlines():
        if "#" in raw:
            raw = _strip_comment(raw)
        if not raw.strip():
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        body = raw.strip()

        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        container = stack[-1][1]

        if body.startswith("- "):
            item = _scalar(body[2:])
            if not isinstance(container, (list, _Undecided)):
                raise ValueError(f"'- ' в не-списке: {raw!r}")
            container.append(item)
            continue

        if ":" not in body:
            raise ValueError(f"нет ':' в строке: {raw!r}")
        key, _, val = body.partition(":")
        key, val = key.strip(), val.strip()
        if not isinstance(container, (dict, _Undecided)):
            raise ValueError(f"ключ в списке: {raw!r}")

        if val == "":
            child = _Undecided(indent)
            container[key] = child
            stack.append((indent, child))
        else:
            container[key] = _scalar(val)

    return _finish(root)


class _Undecided:
    """Блок без решённого типа: решаем по первой дочерней строке."""

    def __init__(self, indent):
        self.indent = indent
        self.map: dict = {}
        self.lst: list = []

    def __setitem__(self, k, v):
        self.map[k] = v

    def append(self, v):
        self.lst.append(v)


def _finish(node):
    if isinstance(node, _Undecided):
        if node.lst:
            return [_finish(v) for v in node.lst]
        if not node.map:
            return None  # `key:` без вложенного блока = null (YAML-семантика)
        return {k: _finish(v) for k, v in node.map.items()}
    if isinstance(node, dict):
        return {k: _finish(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_finish(v) for v in node]
    return node


def _deep_merge(base: dict, overlay: dict) -> dict:
    out = dict(base)
    for k, v in (overlay or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


class Settings:
    def __init__(self, data: dict | None = None):
        self._data = data or {}

    def get(self, path: str, default=None):
        node: Any = self._data
        for part in path.split("."):
            if isinstance(node, dict) and part in node:
                node = node[part]
            else:
                return default
        return node

    def section(self, path: str) -> "Settings":
        node = self.get(path, {})
        return Settings(node if isinstance(node, dict) else {})

    def merged(self, *overlays: dict) -> "Settings":
        data = self._data
        for ov in overlays:
            data = _deep_merge(data, ov or {})
        return Settings(data)

    def with_env(self, prefix: str = "ORC_") -> "Settings":
        """ORC_REVIEW__MAX_MRS=3 → review.max_mrs=3 (двойной '__' = уровень)."""
        overlay: dict = {}
        for k, v in os.environ.items():
            if not k.startswith(prefix):
                continue
            path = k[len(prefix) :].lower().split("__")
            cur = overlay
            for p in path[:-1]:
                cur = cur.setdefault(p, {})
            cur[path[-1]] = _scalar(v)
        return self.merged(overlay)

    @property
    def data(self) -> dict:
        return self._data


def load_settings(*yaml_texts: str, env_prefix: str = "ORC_") -> Settings:
    s = Settings({})
    for text in yaml_texts:
        if text:
            s = s.merged(parse_yaml(text))
    return s.with_env(env_prefix)


# Верхний уровень settings.yaml, который читает код (опечатка в имени секции — молча не работала бы).
KNOWN_SECTIONS = frozenset(
    {
        "autonomy",
        "builds",
        "chat",
        "close_plan",
        "checkout_links",
        "checkouts",
        "claude",
        "coder",
        "opencode",
        "digest",
        "editor",
        "engines",
        "event_jobs",
        "node_health",
        "gitlab_comments",
        "fix_pipeline",
        "git",
        "gitlab",
        "gitlab_chat",
        "inbox",
        "jira",
        "jira_close",
        "jira_comments",
        "lessons",
        "loop",
        "notify",
        "qwen",
        "review",
        "rides",
        "runbooks",
        "scenarios",
        "session",
        "task",
        "task_review",
        "task_watch",
        "usecase_runbooks",
        "user",
        "workspace",
    }
)


_KNOWN_KEYS: tuple | None = None


def known_keys() -> tuple[set, set]:
    """(известные «секция.ключ», секции со свободными ключами) — O5. Известные: ключи поставляемого
    config/settings.yaml + литералы «секция.ключ» в коде + `limit(ctx, "секция", "ключ")`. Свободные — секции,
    которые код берёт целиком словарём (`settings.get("checkouts", {})`): ключи там — имена реп/юзкейсов."""
    global _KNOWN_KEYS
    if _KNOWN_KEYS is not None:
        return _KNOWN_KEYS
    import os

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    keys, free = set(), set()
    try:
        shipped = parse_yaml(open(os.path.join(root, "config", "settings.yaml"), encoding="utf-8").read())
        keys |= {f"{sec}.{k}" for sec, v in shipped.items() if isinstance(v, dict) for k in v}
    except OSError:
        pass
    secs = "|".join(sorted(KNOWN_SECTIONS, key=len, reverse=True))
    lit = re.compile(rf"""["']({secs})\.(\w+)""")
    lim = re.compile(rf"""limit\(\s*\w+\s*,\s*["']({secs})["']\s*,\s*["'](\w+)["']""")
    whole = re.compile(rf"""settings\.get\(\s*["']({secs})["']""")
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in ("tests", "var", ".git", "__pycache__")]
        for f in files:
            if f.endswith(".py"):
                text = open(os.path.join(d, f), encoding="utf-8", errors="ignore").read()
                keys |= {f"{a}.{b}" for a, b in lit.findall(text)} | {f"{a}.{b}" for a, b in lim.findall(text)}
                free |= set(whole.findall(text))
    _KNOWN_KEYS = (keys, free)
    return _KNOWN_KEYS


def validate(settings: "Settings") -> list[str]:
    """Проблемы конфига → строки для лога (пусто — всё в порядке): неизвестные секции и ключи секций (O5:
    опечатка во вложенном ключе молча давала умолчание), нет user.login."""
    data = getattr(settings, "_data", {}) or {}
    # секция — словарь; скаляр верхнего уровня — флаг окружения ORC_<ИМЯ> (ORC_NO_PROXYCHAINS…), не опечатка
    out = [
        f"settings: неизвестная секция `{k}` — опечатка? (известные: config/settings.yaml)"
        for k in sorted(data)
        if k not in KNOWN_SECTIONS and isinstance(data[k], dict)
    ]
    keys, free = known_keys()
    for sec in sorted(data):
        if sec in KNOWN_SECTIONS and sec not in free and isinstance(data[sec], dict):
            out += [
                f"settings: неизвестный ключ `{sec}.{k}` — опечатка? (известные: config/settings.yaml)"
                for k in sorted(data[sec])
                if f"{sec}.{k}" not in keys
            ]
    if not settings.get("user.login"):
        out.append("settings: не задан user.login — логин в GitLab/Jira/Mattermost (config/settings.yaml)")
    return out
